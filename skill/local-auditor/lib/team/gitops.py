"""The build team's git: part clones, tree snapshots, ownership, merges, publishing.

The team never edits the user's repository. Each part works in its own shared clone
(make_clone, on sandbox.create: --shared objects, origin removed, plus the judge's
reserved directory appended to .git/info/exclude). What a part did is read as a tree,
not as a diff against a mutable index: snapshot() stages read-tree/add -A/write-tree
through an ALTERNATE index (GIT_INDEX_FILE), so the clone's real .git/index never
enters the picture and ignored or excluded files never enter the tree. The before/
after tree pair goes through enforce_ownership(), which restores every path the part
was not entitled to touch (the bytes come back from the before tree with cat-file --
a checkout of a tree would rewrite the real index -- and a symlink entry is recreated
as a symlink, never followed), and resets a HEAD the part moved on its own. commit_owned
is the one place the real index is used: it stages only the part's owned paths.

The team branch is assembled in a scratch clone: merge_generation fetches each part
commit (each lives in its part clone's object store) and merges it --no-ff in plan
order, aborting and naming the part on a conflict; fast_forward and reset_to move
work between clones (reset --hard leaves gitignored files alone). One ref goes back
into the user's repository -- publish() fetches refs/heads/qla-result into
refs/heads/qla-team/<run_id>, refuses a run id that is already spent, and re-reads
the ref to make sure it holds what was published; the user's working tree, index
and HEAD are never written.

Every command runs through Git.run: `git -c core.hooksPath=<an empty dir>` with the
environment stripped of every GIT_* variable and the fixed team identity (GIT_ID)
put in, so neither a configured hook nor an inherited GIT_DIR/GIT_INDEX_FILE can
steer a command or attribute a commit to a human.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
from dataclasses import dataclass

from lib import testrun
from lib.swarm_engine import sandbox
from lib.team import plan as _plan_rules

GIT_ID = {"GIT_AUTHOR_NAME": "qla-team", "GIT_AUTHOR_EMAIL": "qla-team@localhost",
          "GIT_COMMITTER_NAME": "qla-team", "GIT_COMMITTER_EMAIL": "qla-team@localhost"}
RESULT_REF = "refs/heads/qla-result"
RESERVED = _plan_rules.RESERVED


class GitError(RuntimeError):
    """A git command exited non-zero, or a ref did not read back as it should have."""


class MergeConflict(RuntimeError):
    """A part's commit clashes with the team branch; its merge is aborted."""


class Git:
    """The team's git runner. hooks_dir is an existing EMPTY directory: pinning
    core.hooksPath there (a command-line -c, so it beats any repo or global config)
    is how this module guarantees that no hook of the user's -- or of a rogue file
    inside a clone -- ever runs for a team command."""

    def __init__(self, hooks_dir: str):
        self.hooks_dir = str(hooks_dir)

    def _env(self, extra):
        """The subprocess environment: os.environ with every GIT_* name gone (a GIT_DIR
        or GIT_INDEX_FILE inherited from whoever launched the team would point git at
        a different repository or index than the cwd says), the team identity added,
        then the caller's own additions on top."""
        env = {name: value for name, value in os.environ.items()
               if not name.startswith("GIT_")}
        env.update(GIT_ID)
        if extra:
            env.update(extra)
        return env

    def _spawn(self, cwd, args, extra, data=None):
        cmd = ["git", "-c", "core.hooksPath=%s" % self.hooks_dir]
        cmd += [str(a) for a in args]
        if data is None:
            return subprocess.run(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                  capture_output=True, env=self._env(extra))
        return subprocess.run(cmd, cwd=str(cwd), input=data,
                              capture_output=True, env=self._env(extra))

    def _fail(self, cwd, args, p):
        raise GitError("git %s failed in %s: %s"
                       % (" ".join(str(a) for a in args), cwd,
                          (p.stderr or b"").decode("utf-8", "replace").strip()))

    def run(self, cwd: str, *args: str, check: bool = True,
            env: "dict | None" = None) -> str:
        """git -c core.hooksPath=<hooks_dir> <args> in cwd, stdin from DEVNULL.
        The stdout, minus one trailing newline. A non-zero exit raises GitError when
        check; with check=False the (possibly empty) output comes back and the caller
        reads the meaning out of it."""
        p = self._spawn(cwd, args, env)
        if check and p.returncode != 0:
            self._fail(cwd, args, p)
        out = p.stdout.decode("utf-8", "surrogateescape")
        return out[:-1] if out.endswith("\n") else out

    def blob(self, cwd: str, rev: str) -> bytes:
        """The exact bytes of a blob. run() cannot serve this: it strips one trailing
        newline, and a file's last newline is part of the file."""
        p = self._spawn(cwd, ("cat-file", "blob", rev), None)
        if p.returncode != 0:
            self._fail(cwd, ("cat-file", "blob", rev), p)
        return p.stdout


@contextlib.contextmanager
def _stripped_git_env():
    """The GIT_* names out of os.environ for the duration of the block (they go back
    after), so an inherited GIT_DIR cannot redirect the clone's git calls -- the code
    inside (sandbox.create) spawns git with the inherited environment."""
    saved = {name: os.environ.pop(name) for name in list(os.environ)
             if name.startswith("GIT_")}
    try:
        yield
    finally:
        os.environ.update(saved)


def make_clone(git: Git, repo: str, dest: str) -> str:
    """A part's shared clone of the repository holding repo, at dest: sandbox.create
    (--shared objects, no origin, detached HEAD, <dest>.base beside it), with the
    judge's reserved directory added to .git/info/exclude so a part's `git add -A`
    can never stage a file there -- not even into the snapshot's alternate index.
    Returns the clone's HEAD, which is the repository's HEAD (the base)."""
    with _stripped_git_env():
        clone = str(sandbox.create(testrun.toplevel(repo), dest))
    exclude = os.path.join(clone, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    tail = ""
    try:
        with open(exclude, "rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                tail = "\n"
    except OSError:
        pass                              # no exclude file yet: the line starts it
    with open(exclude, "a", encoding="utf-8") as fh:
        fh.write(tail + RESERVED + "\n")
    return git.run(clone, "rev-parse", "HEAD")


def snapshot(git: Git, clone: str, base: str, index_path: str) -> str:
    """The tree of the clone's working tree measured against base, staged through the
    alternate index at index_path: read-tree <base>, add -A, write-tree -- every one
    of them with GIT_INDEX_FILE pointing at index_path, which is removed afterwards.
    Ignored and excluded files never enter the tree; the clone's real .git/index is
    never part of the sequence and stays byte-identical. The path (and its .lock) is
    also cleared BEFORE the sequence: a snapshot whose process was killed leaves a
    lock behind, and git refuses to write an index over a lock that exists -- without
    this the dead run's leftover would poison every later snapshot."""
    idx = str(index_path)
    for stale in (idx, idx + ".lock"):
        with contextlib.suppress(OSError):
            os.remove(stale)
    env = {"GIT_INDEX_FILE": idx}
    try:
        git.run(clone, "read-tree", base, env=env)
        git.run(clone, "add", "-A", env=env)
        return git.run(clone, "write-tree", env=env)
    finally:
        for leftover in (idx, idx + ".lock"):
            with contextlib.suppress(OSError):
                os.remove(leftover)


def tree_of(git: Git, wt: str, index_path: str) -> str:
    """The working tree's current state as a tree, by the alternate-index snapshot."""
    return snapshot(git, wt, "HEAD", index_path)


@dataclass(frozen=True)
class Finding:
    path: str
    kind: str        # one of "out_of_scope", "protected", "symlink_escape", "head_moved"


def _tree_entries(git: Git, clone: str, tree: str) -> dict:
    """path -> (mode, blob sha) for every leaf of a tree, read from ONE `ls-tree
    -r -z` (NUL per record: no C-quoting, and -- decisively -- no pathspec is ever
    handed to git). `ls-tree <tree> -- <path>` and `<tree>:<path>` apply git's glob
    magic to the name, so a tracked `src/ui/a[1].py` would match nothing (and be
    deleted as "absent" by a restore) or match the wrong sibling (`x*.py`), and a
    `<tree>:<glob>` rev would abort the whole enforcement."""
    out = git.run(clone, "ls-tree", "-r", "-z", tree)
    entries = {}
    for record in out.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        mode, _type, sha = meta.split(" ", 2)
        entries[path] = (mode, sha)
    return entries


def _inside(root: str, target: str) -> bool:
    root = os.path.realpath(root)
    return target == root or target.startswith(root + os.sep)


def rmtree(path: str) -> None:
    """Remove a directory tree, read-only files included (git objects on Windows),
    and raise OSError when anything is left: sandbox._rmtree swallows per-file errors,
    and a delete that silently failed must still reach the report's cleanup errors."""
    sandbox._rmtree(path)
    if os.path.lexists(path):
        raise OSError("could not remove %s (a file in it may be open)" % path)


def _clear(full: str) -> None:
    """Take one path out of the working tree without ever following a symlink."""
    if os.path.islink(full) or os.path.isfile(full):
        os.unlink(full)
    elif os.path.isdir(full):
        rmtree(full)


def _restore(git: Git, clone: str, before_entries: dict, path: str) -> None:
    """Put path back the way the before tree had it -- blob bytes and mode restored by
    hand (cat-file on the entry's sha, not checkout: a tree checkout rewrites the
    clone's real index; the exec bit comes from the ls-tree mode, a mode-120000 entry
    is recreated with os.symlink) -- or delete it when the before tree did not have
    it. The lookup is a dict hit on the ls-tree -z enumeration: a name with glob
    characters is the literal string it is."""
    full = os.path.join(clone, *path.split("/"))
    _clear(full)
    entry = before_entries.get(path)
    if entry is None:
        return
    mode, sha = entry
    parent = os.path.dirname(full)
    if parent:
        os.makedirs(parent, exist_ok=True)
    data = git.blob(clone, sha)
    if mode == "120000":
        _write_link(data, full)
        return
    with open(full, "wb") as fh:
        fh.write(data)
    os.chmod(full, 0o755 if mode == "100755" else 0o644)


def _write_link(data: bytes, full: str) -> None:
    """A mode-120000 entry: a symlink -- or, on Windows without the symlink privilege
    (no Developer Mode, not elevated), a plain file holding the link text, which is
    what Git for Windows itself checks out there (core.symlinks=false)."""
    try:
        os.symlink(os.fsdecode(data), full)
    except OSError:
        if os.name != "nt":
            raise
        with open(full, "wb") as fh:
            fh.write(data)


def _identical(full: str, mode: str, data: bytes) -> bool:
    """True when a working-tree path already holds exactly this entry: a mode-120000
    leaf compares as a symlink (its target text against the blob bytes), anything
    else as a plain file -- never a symlink, never through one -- with the same bytes
    and the same exec bit. A match means the copy has nothing to change there."""
    nt = os.name == "nt"
    if mode == "120000":
        if os.path.islink(full):
            return os.fsencode(os.readlink(full)) == data
        if not nt:
            return False
        # Windows: _write_link's fallback -- a plain file holding the link text
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    try:
        with open(full, "rb") as fh:
            if fh.read() != data:
                return False
        if nt or mode == "120000":        # Windows files carry no exec bit to compare
            return True
        return (os.stat(full).st_mode & 0o755) == (0o755 if mode == "100755"
                                                   else 0o644)
    except OSError:
        return False


def hand_over(git: Git, src_clone: str, dst_clone: str, plan, owner_id: str,
              index_path: str) -> list:
    """hand_over_from_tree over the owner's working tree as it is now (one
    tree_of snapshot through index_path). The contract is documented there."""
    src_clone = str(src_clone)
    return hand_over_from_tree(git, src_clone, tree_of(git, src_clone, index_path),
                               dst_clone, plan, owner_id)


def hand_over_from_tree(git: Git, src_clone: str, tree_sha: str, dst_clone: str,
                        plan, owner_id: str) -> list:
    """Bring one part's owned files from its clone into another part's clone, exactly
    as the owner's working tree holds them. The source is one tree that lives in
    src_clone's object store (hand_over passes the owner's tree_of snapshot; the
    green-commit path passes a tree it saved earlier): for every leaf the plan gives to owner_id the
    blob bytes -- read from the SRC clone, whose object store holds even the owner's
    uncommitted blobs -- and the ls-tree mode are written into dst_clone by hand, the
    same byte-and-mode handling _restore uses (the exec bit from the mode, a
    mode-120000 entry recreated with os.symlink, never followed; a dst entry that
    already holds exactly those bytes and that mode is left as it is). Then every
    owner-owned path git lists in dst_clone -- tracked, or untracked and not
    ignored (ls-files --cached --others --exclude-standard) -- and which the
    snapshot does not have is _clear'ed. An ignored file (a requester's installed
    dependencies: node_modules, .venv, *.egg-info) is neither copied nor deleted:
    the snapshot never holds it, so it is nobody's to speak for. Deletions run
    before the writes, and NOTHING in dst_clone is ever read, written or deleted
    THROUGH a symlinked ancestor: an owned stray under one is left alone and the
    symlinked ancestor itself is cleared when the owner owns it, and every write
    first clears any symlinked ancestor of the leaf it is about to place. What
    lies outside dst_clone is never touched. A path owned by anyone else is never
    touched: what sits in dst_clone under another part's name is that part's own.
    Returns the sorted list of paths whose bytes or presence in dst_clone changed."""
    src_clone, dst_clone = str(src_clone), str(dst_clone)
    src_entries = _tree_entries(git, src_clone, tree_sha)
    changed = set()
    # deletions first: a stray symlink squatting on a directory slot must be gone
    # before any write may makedirs through it
    listed = [x for x in git.run(dst_clone, "ls-files", "-z", "--cached", "--others",
                                 "--exclude-standard").split("\0") if x]
    to_clear = set()
    for rel in listed:
        if rel in src_entries or _plan_rules.owner_of(plan, rel) != owner_id:
            continue
        if not os.path.lexists(os.path.join(dst_clone, *rel.split("/"))):
            continue                        # listed but gone from disk: nothing to clear
        parts = rel.split("/")
        blocked = None
        for i in range(1, len(parts)):
            # never unlink THROUGH a symlinked ancestor: the bytes the link leads
            # to live outside dst_clone and are not this path's to delete
            if os.path.islink(os.path.join(dst_clone, *parts[:i])):
                blocked = "/".join(parts[:i])
                break
        if blocked is None:
            to_clear.add(rel)
        elif _plan_rules.owner_of(plan, blocked) == owner_id:
            # the symlink itself is what stands in the way: the owner's to clear
            to_clear.add(blocked)
    for rel in sorted(to_clear):
        _clear(os.path.join(dst_clone, *rel.split("/")))
        changed.add(rel)
    for path in sorted(src_entries):
        if _plan_rules.owner_of(plan, path) != owner_id:
            continue
        dirs = path.split("/")[:-1]
        for i in range(1, len(dirs) + 1):
            # nothing reads, clears or writes THROUGH a symlinked ancestor: the
            # ancestor inside dst_clone goes FIRST, so _identical and _clear below
            # see only the clone's own paths (and never reach outside them)
            ancestor = os.path.join(dst_clone, *dirs[:i])
            if os.path.islink(ancestor):
                _clear(ancestor)
        mode, sha = src_entries[path]
        data = git.blob(src_clone, sha)
        full = os.path.join(dst_clone, *path.split("/"))
        if _identical(full, mode, data):
            continue
        _clear(full)
        parent = os.path.dirname(full)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if mode == "120000":
            _write_link(data, full)
        else:
            with open(full, "wb") as fh:
                fh.write(data)
            os.chmod(full, 0o755 if mode == "100755" else 0o644)
        changed.add(path)
    return sorted(changed)


def enforce_ownership(git: Git, clone: str, part, plan, before_tree: str,
                      after_tree: str, base: str, head_before: str,
                      manifest_exempt: bool = False) -> list:
    """What the part changed between the two trees, judged against the plan:

    a HEAD it moved on its own is reset --soft back (the work stays in the working
    tree); a path no part owns, or one its owner may not rewrite because it is
    protected (a tracked test file or test/pytest config, plan.is_protected), is
    restored from the before tree; an owned symlink whose target resolves outside
    the clone is unlinked, never followed. A path that is protected AND unowned is
    one finding, out_of_scope. manifest_exempt (roles mode) lets a part edit a
    dependency manifest its Owns: names as a file. Findings come back head_moved first, then one per
    path in diff order."""
    clone = str(clone)
    findings = []
    if git.run(clone, "rev-parse", "HEAD") != head_before:
        git.run(clone, "reset", "--soft", head_before)
        findings.append(Finding("HEAD", "head_moved"))
    # -z, not tab-splitting: diff-tree C-quotes control characters whatever
    # core.quotePath says, and a file whose name holds a tab or a newline would come
    # back as a quoted string that names no file on disk -- silently un-restorable.
    # NUL-separated status/path pairs need no quoting at all.
    out = git.run(clone, "-c", "core.quotePath=false", "diff-tree", "-r",
                  "--name-status", "--no-renames", "-z", before_tree, after_tree)
    fields = out.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    before_entries = _tree_entries(git, clone, before_tree)
    after_entries = _tree_entries(git, clone, after_tree)
    base_entries = _tree_entries(git, clone, base)      # tracked_at_base = a key here
    explicit = (tuple(o for o in part.owns if not o.endswith("/"))
                if manifest_exempt else ())
    for _status, path in zip(fields[0::2], fields[1::2]):
        owner = _plan_rules.owner_of(plan, path)
        offending = None
        if owner != part.id:
            offending = Finding(path, "out_of_scope")
        elif _plan_rules.is_protected(path, path in base_entries, explicit):
            offending = Finding(path, "protected")
        if offending is not None:
            findings.append(offending)
            _restore(git, clone, before_entries, path)
        if owner == part.id and after_entries.get(path, ("",))[0] == "120000":
            # Checked after any restore: a protected path can come back from the
            # before tree as an escaping symlink, and rule 4 catches it there too.
            full = os.path.join(clone, *path.split("/"))
            if os.path.islink(full) and not _inside(clone, os.path.realpath(full)):
                os.unlink(full)
                findings.append(Finding(path, "symlink_escape"))
    return findings


def commit_owned(git: Git, clone: str, part, message: str) -> str:
    """Stage ONLY the part's owned paths (add -A -- <owned...>, through the clone's
    real index -- the one operation that uses it) and commit --no-verify with the
    team identity. Returns the new commit sha, or "" when the owned paths hold
    nothing new -- including when an owned path does not exist at all, in which case
    no staging command runs (an empty pathspec list would stage the whole tree); a
    staging command that FAILS (a stale .git/index.lock, a corrupt
    index) is a GitError, never a silent "". Edits to anyone else's paths stay
    unstaged, uncommitted. The index is reset to HEAD (work tree untouched) before
    the staging: `git commit` commits the whole index, so a coder who ran git add --
    or a reset --soft that left a commit's tree staged -- would otherwise get
    unowned blobs into the part's commit, breaking the promise in the first line."""
    clone = str(clone)
    git.run(clone, "reset", "--quiet")
    tracked = [x for x in git.run(clone, "ls-files", "-z").split("\0") if x]
    stage = []
    for owned in part.owns:
        stem = owned.rstrip("/")
        if not stem:
            continue
        on_disk = os.path.exists(os.path.join(clone, *stem.split("/")))
        in_index = any(t == stem or t.startswith(stem + "/") for t in tracked)
        if on_disk or in_index:                   # git add fatals on a pathspec that
            stage.append(owned)                   # matches nothing: only pass real ones
    if stage:
        # An empty list must never reach git: `git add -A --` with NO pathspec after
        # the -- stages the WHOLE work tree, unowned edits included -- the very
        # thing this function exists to prevent.
        args = ("add", "-A", "--") + tuple(stage)
        p = git._spawn(clone, args, None)
        if p.returncode != 0 and b"did not match any files" not in (p.stderr or b""):
            git._fail(clone, args, p)             # only the filter race ("did not
    if not git.run(clone, "diff", "--cached", "--name-only").strip():
        return ""                                 # match any files") is tolerated
    git.run(clone, "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", message)
    return git.run(clone, "rev-parse", "HEAD")


def _fetch(git: Git, into: str, source: str, rev: str) -> None:
    """One revision of a neighbouring clone, brought into `into` without leaving a
    fetch record. The clones share the base objects by alternates and a local path is
    read directly, so a bare sha -- advertised by no ref -- is fetchable."""
    git.run(into, "fetch", "--no-tags", "--no-write-fetch-head", str(source), rev)


def merge_generation(git: Git, scratch: str, commits: list) -> str:
    """The part commits -- (part_id, sha, clone_path) in plan order, each sha living
    in its part clone's object store -- merged into scratch one --no-ff merge each.
    A CONFLICTING part (unmerged paths in the index) is aborted -- the scratch tree
    is left as it was -- and named with the paths it clashed on. A merge that died
    for any other reason (scratch's uncommitted edits blocked it, say) started no
    merge to abort and leaves no unmerged paths: that is a GitError, the ordinary
    command-failure answer, not a MergeConflict. Returns the final HEAD sha."""
    scratch = str(scratch)
    for part_id, sha, clone_path in commits:
        _fetch(git, scratch, clone_path, sha)
        args = ("-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-edit",
                "-m", "team: merge %s" % part_id, sha)
        p = git._spawn(scratch, args, None)
        if p.returncode != 0:
            unmerged = [x for x in git.run(scratch, "diff", "--name-only", "-z",
                                           "--diff-filter=U").split("\0") if x]
            started = os.path.isfile(os.path.join(scratch, ".git", "MERGE_HEAD"))
            if started and unmerged:
                git.run(scratch, "merge", "--abort", check=False)
                raise MergeConflict("part '%s' does not merge cleanly: %s"
                                    % (part_id, ", ".join(unmerged)))
            git._fail(scratch, args, p)
    return git.run(scratch, "rev-parse", "HEAD")


def fast_forward(git: Git, scratch: str, clone: str, sha: str) -> str:
    """Move scratch up onto a clone's commit when nothing has diverged: fetch the
    sha from the clone, merge --ff-only. Returns the new HEAD."""
    scratch, clone = str(scratch), str(clone)
    _fetch(git, scratch, clone, sha)
    git.run(scratch, "merge", "--ff-only", sha)
    return git.run(scratch, "rev-parse", "HEAD")


def reset_to(git: Git, clone: str, scratch: str, sha: str) -> None:
    """Put a clone exactly on scratch's sha: fetch it from scratch, reset --hard.
    reset --hard only touches tracked files, so what the clone keeps outside the
    index -- its gitignored files, tests/judge/ -- survives the move."""
    clone, scratch = str(clone), str(scratch)
    _fetch(git, clone, scratch, sha)
    git.run(clone, "reset", "--hard", sha)


def publish(git: Git, repo: str, scratch: str, run_id: str, sha: str) -> str:
    """The one write into the user's repository, and it is only a ref: point
    refs/heads/qla-result in scratch at sha, fetch it into the repo as
    refs/heads/qla-team/<run_id> (a fetch of a new ref writes no worktree, index or
    HEAD entry), and re-read the ref -- a published result that did not land is
    deleted again and refused. A run id whose ref already exists is refused:
    publishing is not a rewrite. Returns the ref name."""
    repo, scratch = str(repo), str(scratch)
    ref = "refs/heads/qla-team/%s" % run_id
    git.run(scratch, "update-ref", RESULT_REF, sha)
    if git.run(repo, "rev-parse", "--verify", "-q", ref, check=False).strip():
        raise GitError("ref %s already exists in %s (a run id is spent once)"
                       % (ref, repo))
    git.run(repo, "fetch", "--no-tags", "--no-write-fetch-head", scratch,
            "%s:%s" % (RESULT_REF, ref))
    if git.run(repo, "rev-parse", ref, check=False).strip() != sha:
        git.run(repo, "update-ref", "-d", ref, check=False)
        raise GitError("publishing %s left %s at another commit; the ref was deleted"
                       % (sha, ref))
    return ref
