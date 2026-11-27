"""The build team's git operations, exercised against real git in tmp_path: shared
part clones, alternate-index snapshots, ownership enforcement, owned-path commits,
the scratch merge, and one published result ref.

The fixture is a small repo (.gitignore, src/api/a.py, src/ui/x.py, tests/test_a.py
tracked) and a two-part plan: api owns src/api/, ui owns src/ui/. _git is the
fixture's own git -- fixed identity, no signing, no line-ending surprises, hooks
pinned to the empty dir, so setup never leans on the machine's gitconfig."""
import os
import pathlib
import shutil
import subprocess

import pytest

from lib.team import gitops, plan

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
needs_symlink = pytest.mark.skipif(os.name == "nt", reason="file symlinks are the point")

API_TEXT = "ALPHA = 1\n"
UI_TEXT = "X = 1\n"
TEST_A = "def test_a():\n    return 1\n"


def _git(hooks_dir, cwd, *args):
    """One fixture git command, run with a fixed identity and a pinned empty
    hooksPath; the stdout, minus the trailing newline. The commands that build the
    fixture and read results back never depend on whoever's account runs pytest."""
    cmd = ["git", "-c", "user.name=qla-fixture",
           "-c", "user.email=qla-fixture@localhost",
           "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
           "-c", "core.hooksPath=%s" % hooks_dir] + [str(a) for a in args]
    p = subprocess.run(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise AssertionError("git %s failed: %s"
                             % (" ".join(args), (p.stderr or p.stdout or "").strip()))
    return (p.stdout or "").rstrip("\n")


@pytest.fixture
def hooks_dir(tmp_path):
    d = tmp_path / "hooks"
    d.mkdir()
    return str(d)


@pytest.fixture
def git(hooks_dir):
    return gitops.Git(hooks_dir)


@pytest.fixture
def repo(tmp_path, hooks_dir):
    """The fixture repository, committed at base."""
    top = tmp_path / "repo"
    (top / "src" / "api").mkdir(parents=True)
    (top / "src" / "ui").mkdir(parents=True)
    (top / "tests").mkdir()
    (top / ".gitignore").write_text("*.pyc\nbuild/\n", encoding="utf-8")
    (top / "src" / "api" / "a.py").write_text(API_TEXT, encoding="utf-8")
    (top / "src" / "ui" / "x.py").write_text(UI_TEXT, encoding="utf-8")
    (top / "tests" / "test_a.py").write_text(TEST_A, encoding="utf-8")
    _git(hooks_dir, top, "init", "-q")
    _git(hooks_dir, top, "add", "-A")
    _git(hooks_dir, top, "commit", "-q", "-m", "base")
    return str(top)


def _plan(*pairs):
    """A plan from (part id, owns) pairs, in the shape plan.parse_plan reads."""
    lines = ["# Goal", "Build the halves.", "",
             "# Test command", "python3 -m pytest -q", "",
             "# Checklist", "- [ ] the suite is green -- check: test tests/test_a.py", ""]
    for pid, owns in pairs:
        lines += ["# Part: %s" % pid, "Owns: %s" % owns, "", "The %s half." % pid, "",
                  "## Checks", "- [ ] %s passes -- check: cmd true" % pid, ""]
    return plan.parse_plan("\n".join(lines))


def _two_part_plan():
    return _plan(("api", "src/api/"), ("ui", "src/ui/"))


def _part(p, pid):
    return next(q for q in p.parts if q.id == pid)


def _commit_file(hooks_dir, repo, rel, text):
    """Track one more file in the fixture repo and commit it (before a clone runs)."""
    path = pathlib.Path(repo) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    _git(hooks_dir, repo, "add", "-A")
    _git(hooks_dir, repo, "commit", "-q", "-m", "track %s" % rel)


def _tree_state(root):
    """A work tree as {relpath: bytes}, .git aside."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for name in filenames:
            full = os.path.join(dirpath, name)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, str(root))] = fh.read()
    return out


def test_make_clone_shared_and_excluded(tmp_path, git, repo, hooks_dir):
    dest = str(tmp_path / "clone")
    sha = gitops.make_clone(git, repo, dest)
    clone = pathlib.Path(dest)
    assert (clone / ".git").is_dir()
    assert (clone / "src" / "api" / "a.py").is_file()          # HEAD is checked out
    alt = clone / ".git" / "objects" / "info" / "alternates"
    assert alt.is_file()
    assert os.path.realpath(repo) in alt.read_text(encoding="utf-8")
    excl = (clone / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert any(line == "tests/judge/" for line in excl.splitlines())
    assert _git(hooks_dir, dest, "remote") == ""
    assert sha == _git(hooks_dir, repo, "rev-parse", "HEAD")


def test_snapshot_ignores_gitignored_and_judge_dir(tmp_path, git, repo):
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    t0 = gitops.snapshot(git, dest, base, idx)
    (tmp_path / "clone" / "tests" / "judge").mkdir()
    (tmp_path / "clone" / "tests" / "judge" / "x.py").write_text("judge = 1\n",
                                                                 encoding="utf-8")
    (tmp_path / "clone" / "build").mkdir()
    (tmp_path / "clone" / "build" / "junk.pyc").write_text("junk\n", encoding="utf-8")
    assert gitops.snapshot(git, dest, base, idx) == t0          # neither entered the tree
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    assert gitops.snapshot(git, dest, base, idx) != t0          # a tracked edit does
    assert not os.path.exists(idx)                              # the alternate is removed


def test_snapshot_does_not_touch_real_index(tmp_path, git, repo):
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    index = pathlib.Path(dest) / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    gitops.snapshot(git, dest, base, str(tmp_path / "alt.index"))
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_restore_out_of_scope_and_protected(tmp_path, git, repo):
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    c = tmp_path / "clone"
    (c / "src" / "ui" / "x.py").write_text("X = 999\n", encoding="utf-8")        # unowned
    (c / "tests" / "test_a.py").write_text("def test_a():\n    return 2\n",
                                           encoding="utf-8")                     # protected, unowned
    (c / "src" / "ui" / "new.py").write_text("NEW = 1\n", encoding="utf-8")      # unowned, new
    (c / "src" / "api" / "a.py").write_text("ALPHA = 42\n", encoding="utf-8")    # owned
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [
        ("src/ui/new.py", "out_of_scope"),
        ("src/ui/x.py", "out_of_scope"),
        ("tests/test_a.py", "out_of_scope"),      # protected AND unowned: one finding
    ]
    assert (c / "src" / "ui" / "x.py").read_text(encoding="utf-8") == UI_TEXT
    assert (c / "tests" / "test_a.py").read_text(encoding="utf-8") == TEST_A
    assert not (c / "src" / "ui" / "new.py").exists()
    assert (c / "src" / "api" / "a.py").read_text(encoding="utf-8") == "ALPHA = 42\n"


def test_protected_inside_owned_dir(tmp_path, git, repo, hooks_dir):
    _commit_file(hooks_dir, repo, "pkg/tests/test_p.py", "def test_p():\n    return 1\n")
    p = _plan(("pkg", "pkg/"), ("ui", "src/ui/"))
    pkg = _part(p, "pkg")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    target = tmp_path / "clone" / "pkg" / "tests" / "test_p.py"
    target.write_text("def test_p():\n    return 99\n", encoding="utf-8")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, pkg, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [("pkg/tests/test_p.py", "protected")]
    assert target.read_text(encoding="utf-8") == "def test_p():\n    return 1\n"


def test_new_test_file_in_owned_dir_allowed(tmp_path, git, repo):
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    new = tmp_path / "clone" / "src" / "api" / "test_new.py"
    new.write_text("def test_new():\n    return 1\n", encoding="utf-8")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert findings == []                     # a part may ADD tests, never rewrite them
    assert new.is_file()


def test_restore_glob_metachar_names(tmp_path, git, repo, hooks_dir):
    """A path whose name carries glob magic must be restored from the before tree
    like any other: `git ls-tree <tree> -- <path>` and `<tree>:<path>` would read
    `a[1].py` as a character class (no match -- the file would be DELETED as "absent
    from before_tree") and `x*.py` as a star (wrong sibling / cat-file GitError).
    The dict-from-ls-tree -z lookup is literal, so it hits."""
    _commit_file(hooks_dir, repo, "src/ui/a[1].py", "ONE = 1\n")
    _commit_file(hooks_dir, repo, "src/ui/x*.py", "STAR = 1\n")
    _commit_file(hooks_dir, repo, "src/ui/xy.py", "SIB = 1\n")
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    ui = tmp_path / "clone" / "src" / "ui"
    (ui / "a[1].py").write_text("TAMPERED\n", encoding="utf-8")
    (ui / "x*.py").write_text("TAMPERED\n", encoding="utf-8")
    (ui / "xy.py").write_text("TAMPERED\n", encoding="utf-8")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [f.path for f in findings] == ["src/ui/a[1].py", "src/ui/x*.py",
                                          "src/ui/xy.py"]
    assert all(f.kind == "out_of_scope" for f in findings)
    assert (ui / "a[1].py").read_text(encoding="utf-8") == "ONE = 1\n"
    assert (ui / "x*.py").read_text(encoding="utf-8") == "STAR = 1\n"
    assert (ui / "xy.py").read_text(encoding="utf-8") == "SIB = 1\n"


def test_head_moved_is_reset(tmp_path, git, repo, hooks_dir):
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 7\n", encoding="utf-8")
    moved = gitops.commit_owned(git, dest, api, "coder committed on their own")
    assert moved and moved != base
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [("HEAD", "head_moved")]
    assert _git(hooks_dir, dest, "rev-parse", "HEAD") == base   # HEAD back...
    assert (tmp_path / "clone" / "src" / "api" / "a.py").read_text(
        encoding="utf-8") == "ALPHA = 7\n"                      # ...the work kept


@needs_symlink
def test_symlink_escape_rejected(tmp_path, git, repo):
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    link = tmp_path / "clone" / "src" / "api" / "link"
    os.symlink("/etc", str(link))
    etc_before = sorted(os.listdir("/etc"))
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [("src/api/link", "symlink_escape")]
    assert not link.is_symlink() and not link.exists()          # unlinked, never followed
    assert sorted(os.listdir("/etc")) == etc_before


@needs_symlink
def test_protected_escaping_symlink_gets_both_findings(tmp_path, git, repo, hooks_dir):
    """A tracked symlink inside tests/ is protected AND a rule-4 subject: restoring
    it from the before tree must not bring an escaping target back onto disk."""
    _commit_file(hooks_dir, repo, "pkg/keep.py", "KEEP = 1\n")
    link = pathlib.Path(repo) / "pkg" / "tests" / "escape"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink("/etc", str(link))
    _git(hooks_dir, repo, "add", "-A")
    _git(hooks_dir, repo, "commit", "-q", "-m", "tracked escaping symlink")
    p = _plan(("pkg", "pkg/"), ("ui", "src/ui/"))
    pkg = _part(p, "pkg")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    clink = tmp_path / "clone" / "pkg" / "tests" / "escape"
    os.unlink(clink)
    os.symlink("/tmp", str(clink))                         # the part rewrote the link
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, pkg, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [
        ("pkg/tests/escape", "protected"),                 # restored from before_tree...
        ("pkg/tests/escape", "symlink_escape"),             # ...then unlinked as an escape
    ]
    assert not clink.is_symlink() and not clink.exists()


def test_commit_owned_stages_only_owned(tmp_path, git, repo, hooks_dir):
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    gitops.make_clone(git, repo, dest)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    (tmp_path / "clone" / "src" / "ui" / "x.py").write_text("X = 999\n", encoding="utf-8")
    sha = gitops.commit_owned(git, dest, api, "api work")
    assert sha and len(sha) == 40
    names = _git(hooks_dir, dest, "show", "--name-only", "--format=", "HEAD").split()
    assert names == ["src/api/a.py"]                            # only the owned edit
    assert _git(hooks_dir, dest, "rev-parse", "HEAD") == sha
    assert (tmp_path / "clone" / "src" / "ui" / "x.py").read_text(
        encoding="utf-8") == "X = 999\n"                         # still uncommitted
    assert gitops.commit_owned(git, dest, api, "nothing new") == ""


def test_merge_generation_two_parts_then_conflict(tmp_path, git, repo, hooks_dir):
    p = _two_part_plan()
    api, ui = _part(p, "api"), _part(p, "ui")
    c_api, c_ui = str(tmp_path / "c_api"), str(tmp_path / "c_ui")
    gitops.make_clone(git, repo, c_api)
    gitops.make_clone(git, repo, c_ui)
    (tmp_path / "c_api" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    (tmp_path / "c_ui" / "src" / "ui" / "x.py").write_text("X = 2\n", encoding="utf-8")
    sha_api = gitops.commit_owned(git, c_api, api, "api work")
    sha_ui = gitops.commit_owned(git, c_ui, ui, "ui work")
    assert sha_api and sha_ui
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    m = gitops.merge_generation(git, scratch, [("api", sha_api, c_api),
                                               ("ui", sha_ui, c_ui)])
    assert m == _git(hooks_dir, scratch, "rev-parse", "HEAD")
    assert (tmp_path / "scratch" / "src" / "api" / "a.py").read_text(
        encoding="utf-8") == "ALPHA = 2\n"
    assert (tmp_path / "scratch" / "src" / "ui" / "x.py").read_text(
        encoding="utf-8") == "X = 2\n"
    assert len(_git(hooks_dir, scratch, "rev-list", "--parents", "-n", "1",
                   m).split()) == 3                              # a real merge commit
    # two clones that rewrite the same file: the pair cannot both merge
    d_one, d_two = str(tmp_path / "d_one"), str(tmp_path / "d_two")
    gitops.make_clone(git, repo, d_one)
    gitops.make_clone(git, repo, d_two)
    (tmp_path / "d_one" / "src" / "api" / "a.py").write_text("ONE\n", encoding="utf-8")
    (tmp_path / "d_two" / "src" / "api" / "a.py").write_text("TWO\n", encoding="utf-8")
    s_one = gitops.commit_owned(git, d_one, api, "one")
    s_two = gitops.commit_owned(git, d_two, api, "two")
    with pytest.raises(gitops.MergeConflict) as ei:
        gitops.merge_generation(git, scratch, [("one", s_one, d_one),
                                               ("two", s_two, d_two)])
    assert "one" in str(ei.value) and "src/api/a.py" in str(ei.value)
    assert _git(hooks_dir, scratch, "status", "--porcelain") == ""
    assert _git(hooks_dir, scratch, "rev-parse", "HEAD") == m


def test_merge_generation_dirty_scratch_is_git_error_not_conflict(tmp_path, git, repo,
                                                                  hooks_dir):
    """The scratch has an uncommitted edit to the very file the incoming commit
    changes: git merge dies BEFORE starting ("Your local changes ... would be
    overwritten"), there are no unmerged paths and no merge to abort -- that is a
    GitError, not a MergeConflict. A real conflict is the other test."""
    p = _two_part_plan()
    api, ui = _part(p, "api"), _part(p, "ui")
    clone = str(tmp_path / "clone")
    gitops.make_clone(git, repo, clone)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    sha = gitops.commit_owned(git, clone, api, "api work")
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    (tmp_path / "scratch" / "src" / "api" / "a.py").write_text("SCRATCH DIRTY\n",
                                                               encoding="utf-8")
    head0 = _git(hooks_dir, scratch, "rev-parse", "HEAD")
    with pytest.raises(gitops.GitError) as ei:
        gitops.merge_generation(git, scratch, [("api", sha, clone)])
    assert not isinstance(ei.value, gitops.MergeConflict)
    assert "merge" in str(ei.value)
    assert _git(hooks_dir, scratch, "rev-parse", "HEAD") == head0
    assert _git(hooks_dir, scratch, "status", "--porcelain") == " M src/api/a.py"


def test_commit_owned_staging_failure_raises(tmp_path, git, repo, hooks_dir):
    """A stale .git/index.lock (killed git, another process) makes the staging
    command fail outright -- commit_owned must raise GitError, not return "" as if
    the part simply had nothing to commit."""
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    gitops.make_clone(git, repo, dest)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    (pathlib.Path(dest) / ".git" / "index.lock").write_bytes(b"")   # the stale lock
    with pytest.raises(gitops.GitError):
        gitops.commit_owned(git, dest, api, "blocked")
    (pathlib.Path(dest) / ".git" / "index.lock").unlink()


@pytest.mark.skipif(os.name == "nt", reason="chmod 000 is a POSIX concept")
def test_commit_owned_add_failure_raises(tmp_path, git, repo, hooks_dir):
    """And when the reset-to-HEAD succeeds but `git add` itself fails (an owned file
    the team cannot read), the "" return is reserved for genuinely nothing-staged:
    the failure surfaces as GitError rather than a silent nothing-to-commit."""
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    gitops.make_clone(git, repo, dest)
    owned = tmp_path / "clone" / "src" / "api" / "a.py"
    owned.write_text("ALPHA = 2\n", encoding="utf-8")
    owned.chmod(0o000)                             # add cannot hash it; reset can
    try:
        with pytest.raises(gitops.GitError):
            gitops.commit_owned(git, dest, api, "unreadable owned edit")
    finally:
        owned.chmod(0o644)


def test_commit_owned_missing_owned_path_stages_nothing(tmp_path, git, repo, hooks_dir):
    """A part whose owned path does not exist in the clone at all (it created
    nothing): the filtered pathspec list is empty, and spawning `git add -A --` with
    no pathspec would stage the WHOLE work tree -- unowned edits included. Staging
    is skipped entirely, "" is returned, HEAD unmoved, nothing in the index."""
    p = _plan(("api", "src/api/"), ("docs", "docs/"))
    docs = _part(p, "docs")
    dest = str(tmp_path / "clone")
    gitops.make_clone(git, repo, dest)
    head0 = _git(hooks_dir, dest, "rev-parse", "HEAD")
    (tmp_path / "clone" / "src" / "ui" / "x.py").write_text("X = 555\n", encoding="utf-8")
    (tmp_path / "clone" / "README.md").write_text("unowned noise\n", encoding="utf-8")
    assert gitops.commit_owned(git, dest, docs, "nothing owned") == ""
    assert _git(hooks_dir, dest, "rev-parse", "HEAD") == head0
    assert _git(hooks_dir, dest, "diff", "--cached", "--name-only") == ""
    assert _git(hooks_dir, dest, "status", "--porcelain") == \
        " M src/ui/x.py\n?? README.md"


def test_fast_forward_and_reset(tmp_path, git, repo, hooks_dir):
    p = _two_part_plan()
    api, ui = _part(p, "api"), _part(p, "ui")
    clone = str(tmp_path / "clone")
    gitops.make_clone(git, repo, clone)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 5\n", encoding="utf-8")
    sha = gitops.commit_owned(git, clone, api, "api work")
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    got = gitops.fast_forward(git, scratch, clone, sha)
    assert got == sha
    assert _git(hooks_dir, scratch, "rev-parse", "HEAD") == sha
    assert (tmp_path / "scratch" / "src" / "api" / "a.py").read_text(
        encoding="utf-8") == "ALPHA = 5\n"
    # a clone that drifted on its own: a commit, a dirty edit, and ignored files
    c2 = str(tmp_path / "c2")
    gitops.make_clone(git, repo, c2)
    (tmp_path / "c2" / "src" / "ui" / "x.py").write_text("X = 42\n", encoding="utf-8")
    assert gitops.commit_owned(git, c2, ui, "drift")
    (tmp_path / "c2" / "src" / "api" / "a.py").write_text("DIRTY\n", encoding="utf-8")
    (tmp_path / "c2" / "tests" / "judge").mkdir()
    (tmp_path / "c2" / "tests" / "judge" / "keep.py").write_text("keep\n", encoding="utf-8")
    (tmp_path / "c2" / "build").mkdir()
    (tmp_path / "c2" / "build" / "o.pyc").write_text("junk\n", encoding="utf-8")
    gitops.reset_to(git, c2, scratch, sha)
    assert _git(hooks_dir, c2, "rev-parse", "HEAD") == sha
    assert (tmp_path / "c2" / "src" / "ui" / "x.py").read_text(encoding="utf-8") == UI_TEXT
    assert (tmp_path / "c2" / "src" / "api" / "a.py").read_text(
        encoding="utf-8") == "ALPHA = 5\n"
    assert (tmp_path / "c2" / "tests" / "judge" / "keep.py").is_file()   # ignored survive
    assert (tmp_path / "c2" / "build" / "o.pyc").is_file()


def test_publish_refuses_existing_ref_and_verifies(tmp_path, git, repo, hooks_dir):
    p = _two_part_plan()
    api = _part(p, "api")
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    (tmp_path / "scratch" / "src" / "api" / "a.py").write_text("ALPHA = 3\n", encoding="utf-8")
    sha = gitops.commit_owned(git, scratch, api, "the result")
    head0 = _git(hooks_dir, repo, "rev-parse", "HEAD")
    index0 = (pathlib.Path(repo) / ".git" / "index").read_bytes()
    work0 = _tree_state(repo)
    ref = gitops.publish(git, repo, scratch, "r1", sha)
    assert ref == "refs/heads/qla-team/r1"
    assert _git(hooks_dir, repo, "rev-parse", ref) == sha
    assert _git(hooks_dir, repo, "rev-parse", "HEAD") == head0       # HEAD unmoved
    assert (pathlib.Path(repo) / ".git" / "index").read_bytes() == index0
    assert _tree_state(repo) == work0                                 # work tree unmoved
    assert (pathlib.Path(repo) / "src" / "api" / "a.py").read_text(
        encoding="utf-8") == API_TEXT
    with pytest.raises(gitops.GitError):                              # a spent run id
        gitops.publish(git, repo, scratch, "r1", sha)


def test_hooks_never_run(tmp_path, git, repo, hooks_dir):
    """core.hooksPath points at executable hooks in the repo and in every clone,
    yet no team command fires one: the -c core.hooksPath=<empty dir> pin of Git.run
    beats the config for every command this module runs."""
    p = _two_part_plan()
    api = _part(p, "api")
    evil = tmp_path / "evil-hooks"
    evil.mkdir()
    marker = tmp_path / "hook-marker"
    for name in ("pre-commit", "post-commit", "post-merge", "reference-transaction"):
        f = evil / name
        f.write_text("#!/bin/sh\ntouch '%s'\n" % marker, encoding="utf-8", newline="\n")
        f.chmod(0o755)
    clone = str(tmp_path / "clone")
    gitops.make_clone(git, repo, clone)
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    for where in (repo, clone, scratch):
        _git(hooks_dir, where, "config", "core.hooksPath", str(evil))
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 6\n", encoding="utf-8")
    sha = gitops.commit_owned(git, clone, api, "api work")
    m = gitops.merge_generation(git, scratch, [("api", sha, clone)])
    ref = gitops.publish(git, repo, scratch, "r7", m)
    assert _git(hooks_dir, repo, "rev-parse", ref) == m
    assert not marker.exists()


def test_git_env_is_stripped(tmp_path, git, repo, monkeypatch):
    """A GIT_DIR left in the caller's environment cannot steer Git.run: every GIT_*
    name is out of the subprocess environment before git sees it."""
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    head = git.run(repo, "rev-parse", "HEAD")
    assert len(head) == 40 and all(c in "0123456789abcdef" for c in head)
    assert git.run(repo, "status", "--porcelain") == ""


def test_make_clone_ignores_inherited_git_env(tmp_path, git, repo, monkeypatch):
    """sandbox.create spawns git with the inherited environment, so make_clone takes
    the GIT_* names out for the call: a GIT_DIR/GIT_WORK_TREE pointing at nothing (or
    at something else) cannot redirect the clone away from the repo."""
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    dest = str(tmp_path / "clone")
    sha = gitops.make_clone(git, repo, dest)
    assert sha == git.run(repo, "rev-parse", "HEAD")
    assert (tmp_path / "clone" / ".git").is_dir()


def test_snapshot_failure_removes_index(tmp_path, git, repo):
    """A failing snapshot still removes the alternate index -- a leftover from a
    killed run is never left to poison the next call, and the retry is clean."""
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = tmp_path / "alt.index"
    idx.write_bytes(b"not an index at all")             # the leftover of a dead run
    with pytest.raises(gitops.GitError):                # read-tree refuses the base
        gitops.snapshot(git, dest, "f" * 40, str(idx))
    assert not idx.exists()
    assert len(gitops.snapshot(git, dest, base, str(idx))) == 40      # clean retry


def test_restore_is_byte_exact(tmp_path, git, repo, hooks_dir):
    """Edge cases of the restore path: a tracked file whose bytes are not valid
    UTF-8 and that ends without a newline comes back byte-identical, a deleted
    mode-100755 entry is recreated with its exec bit from the tree, and a path
    whose name holds spaces and undecodable bytes survives the diff-tree/ls-tree/
    cat-file round trip (quotePath off, bytes surrogateescape-decoded and fs-
    encoded back unchanged)."""
    binp = pathlib.Path(repo) / "src" / "ui" / "bin.dat"
    binp.write_bytes(b"raw\xff\xfe no newline")
    shp = pathlib.Path(repo) / "src" / "ui" / "run.sh"
    shp.write_bytes(b"#!/bin/sh\necho hi")
    shp.chmod(0o755)
    weird_rel = "src/ui/we ird—\udcff.py"        # spaces, non-ASCII, an invalid byte
    (pathlib.Path(repo) / weird_rel).write_bytes(b"weird\xff\x00name")
    tab_rel = "src/ui/ta\tb\nname.py"             # tab and newline: always C-quoted
    (pathlib.Path(repo) / tab_rel).write_bytes(b"tabbed name\n")
    _git(hooks_dir, repo, "-c", "core.fileMode=true", "add", "-A")
    _git(hooks_dir, repo, "commit", "-q", "-m", "more ui")
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    cbin = tmp_path / "clone" / "src" / "ui" / "bin.dat"
    csh = tmp_path / "clone" / "src" / "ui" / "run.sh"
    cweird = pathlib.Path(dest) / weird_rel
    ctab = pathlib.Path(dest) / tab_rel
    if os.name != "nt":
        assert csh.stat().st_mode & 0o111                               # checkout kept it
    cbin.write_bytes(b"clobbered\xff")
    os.unlink(csh)
    cweird.write_bytes(b"nope")
    ctab.write_bytes(b"tampered")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [(f.path, f.kind) for f in findings] == [
        ("src/ui/bin.dat", "out_of_scope"),
        ("src/ui/run.sh", "out_of_scope"),
        (tab_rel, "out_of_scope"),
        (weird_rel, "out_of_scope"),
    ]
    assert cbin.read_bytes() == b"raw\xff\xfe no newline"
    assert csh.read_bytes() == b"#!/bin/sh\necho hi"
    assert cweird.read_bytes() == b"weird\xff\x00name"
    assert ctab.read_bytes() == b"tabbed name\n"
    if os.name != "nt":                         # the exec bit is a POSIX concept
        assert os.stat(csh).st_mode & 0o111 == 0o111


def test_snapshot_recovers_from_stale_lock(tmp_path, git, repo):
    """A snapshot whose process was killed (SIGKILL -- no finally ran) leaves its
    index lock behind; the next snapshot must not be poisoned by a lock its own dead
    predecessor wrote, because git refuses to write an index over one that exists."""
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = tmp_path / "alt.index"
    lock = tmp_path / "alt.index.lock"
    idx.write_bytes(b"")                                   # a half-written index and
    lock.write_bytes(b"")                                  # the lock it died holding
    tree = gitops.snapshot(git, dest, base, str(idx))
    assert len(tree) == 40
    assert not idx.exists() and not lock.exists()


def test_fast_forward_refuses_non_ff(tmp_path, git, repo, hooks_dir):
    """fast_forward only moves a clone up: when scratch has its own commit and the
    sha does not descend from it, merge --ff-only fails loudly (GitError) and scratch
    is left exactly where it was."""
    p = _two_part_plan()
    api, ui = _part(p, "api"), _part(p, "ui")
    clone = str(tmp_path / "clone")
    gitops.make_clone(git, repo, clone)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 9\n", encoding="utf-8")
    sha = gitops.commit_owned(git, clone, api, "api work")
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    (tmp_path / "scratch" / "src" / "ui" / "x.py").write_text("X = 3\n", encoding="utf-8")
    own = gitops.commit_owned(git, scratch, ui, "scratch's own commit")
    with pytest.raises(gitops.GitError) as ei:
        gitops.fast_forward(git, scratch, clone, sha)
    assert "merge" in str(ei.value)
    assert _git(hooks_dir, scratch, "rev-parse", "HEAD") == own


def test_commit_owned_ignores_pre_staged_unowned(tmp_path, git, repo, hooks_dir):
    """commit_owned commits the index, so the index must be its own doing: a coder
    who ran git add -- or an enforce reset --soft that left a commit's tree staged --
    must not get unowned blobs into the part's commit. Staging starts from HEAD."""
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    gitops.make_clone(git, repo, dest)
    (tmp_path / "clone" / "src" / "api" / "a.py").write_text("ALPHA = 2\n", encoding="utf-8")
    (tmp_path / "clone" / "src" / "ui" / "x.py").write_text("X = 777\n", encoding="utf-8")
    _git(hooks_dir, dest, "add", "-A")                     # the coder stages everything
    sha = gitops.commit_owned(git, dest, api, "api only")
    assert sha
    names = _git(hooks_dir, dest, "show", "--name-only", "--format=", "HEAD").split()
    assert names == ["src/api/a.py"]
    assert (tmp_path / "clone" / "src" / "ui" / "x.py").read_text(
        encoding="utf-8") == "X = 777\n"                   # work tree edit survives unstaged


def test_publish_unknown_sha_refused(tmp_path, git, repo, hooks_dir):
    """Publishing a sha the scratch does not hold fails at the update-ref in scratch,
    before the user's repository is ever asked for anything."""
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    with pytest.raises(gitops.GitError) as ei:
        gitops.publish(git, repo, scratch, "rX", "f" * 40)
    assert "update-ref" in str(ei.value)
    assert _git(hooks_dir, repo, "for-each-ref", "refs/heads/qla-team") == ""


def test_publish_deletes_ref_when_verify_fails(tmp_path, repo, hooks_dir):
    """The re-verify arm: when the ref does not read back at the published sha, the
    ref is deleted again and the publish is refused (a lying runner stands in for
    the corruption real git will not produce on command)."""
    class LyingGit(gitops.Git):
        def run(self, cwd, *args, check=True, env=None):
            if args and args[0] == "rev-parse" and len(args) > 1 \
                    and args[1].startswith("refs/heads/qla-team/"):
                return "0" * 40                 # the ref reads wrong, however it got there
            return super().run(cwd, *args, check=check, env=env)

    p = _two_part_plan()
    api = _part(p, "api")
    git = LyingGit(hooks_dir)
    scratch = str(tmp_path / "scratch")
    gitops.make_clone(git, repo, scratch)
    (tmp_path / "scratch" / "src" / "api" / "a.py").write_text("ALPHA = 3\n", encoding="utf-8")
    sha = gitops.commit_owned(git, scratch, api, "the result")
    with pytest.raises(gitops.GitError) as ei:
        gitops.publish(git, repo, scratch, "rV", sha)
    assert "qla-team/rV" in str(ei.value)
    assert _git(hooks_dir, repo, "for-each-ref", "refs/heads/qla-team") == ""
