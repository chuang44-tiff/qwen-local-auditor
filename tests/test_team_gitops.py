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
import stat
import subprocess

import pytest

from lib.team import gitops, plan
from team_fixtures import odd_names_supported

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


def test_odd_names_supported_survives_a_raising_decode(tmp_path, monkeypatch):
    """The Windows shape of an undecodable name: there os.fsdecode(b"\\xff") raises
    UnicodeDecodeError instead of handing back a surrogate escape, and the probe
    must read that refusal as False, never crash the test that asked. Linux
    decodes b"\\xff" itself, so the raise is simulated by the monkeypatch: the
    decode belongs inside the probe's try."""
    def raising_decode(name):
        if isinstance(name, str):
            return name                              # fsdecode's own str rule
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(os, "fsdecode", raising_decode)
    assert odd_names_supported(tmp_path, b"\xff.py") is False
    assert list(tmp_path.iterdir()) == []        # nothing half-created was left


def test_restore_glob_metachar_names(tmp_path, git, repo, hooks_dir):
    """A path whose name carries glob magic must be restored from the before tree
    like any other: `git ls-tree <tree> -- <path>` and `<tree>:<path>` would read
    `a[1].py` as a character class (no match -- the file would be DELETED as "absent
    from before_tree") and `x*.py` as a star (wrong sibling / cat-file GitError).
    The dict-from-ls-tree -z lookup is literal, so it hits. Windows refuses some
    glob characters in a file name outright, so the name list is whatever this
    filesystem accepts (on Linux all three are)."""
    glob_names = [("a[1].py", "ONE = 1\n"), ("x*.py", "STAR = 1\n"),
                  ("xy.py", "SIB = 1\n")]
    kept = [(name, text) for name, text in glob_names
            if odd_names_supported(tmp_path, name.encode("utf-8"))]
    if not kept:
        pytest.skip("the filesystem refuses every glob-metacharacter name planted "
                    "here (Windows refuses * and some other glob characters in a "
                    "file name)")
    for name, text in kept:
        _commit_file(hooks_dir, repo, "src/ui/" + name, text)
    p = _two_part_plan()
    api = _part(p, "api")
    dest = str(tmp_path / "clone")
    base = gitops.make_clone(git, repo, dest)
    idx = str(tmp_path / "alt.index")
    before_tree = gitops.tree_of(git, dest, idx)
    ui = tmp_path / "clone" / "src" / "ui"
    for name, _text in kept:
        (ui / name).write_text("TAMPERED\n", encoding="utf-8")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    assert [f.path for f in findings] == sorted("src/ui/" + name
                                                for name, _text in kept)
    assert all(f.kind == "out_of_scope" for f in findings)
    for name, text in kept:
        assert (ui / name).read_text(encoding="utf-8") == text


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
    api = _part(p, "api")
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
    encoded back unchanged). APFS refuses names that are not valid UTF-8 (EILSEQ)
    and Windows refuses tabs and newlines, so the odd names are whatever this
    filesystem accepts -- the byte-exact part runs everywhere (on Linux: all of
    it)."""
    binp = pathlib.Path(repo) / "src" / "ui" / "bin.dat"
    binp.write_bytes(b"raw\xff\xfe no newline")
    shp = pathlib.Path(repo) / "src" / "ui" / "run.sh"
    shp.write_bytes(b"#!/bin/sh\necho hi")
    shp.chmod(0o755)
    odd_files = [
        ("src/ui/we ird—\udcff.py", b"weird\xff\x00name"),  # spaces, non-ASCII, an invalid byte
        ("src/ui/ta\tb\nname.py", b"tabbed name\n"),        # tab and newline: always C-quoted
    ]
    kept = [(rel, data) for rel, data in odd_files
            if odd_names_supported(tmp_path,
                                   rel.encode("utf-8", "surrogateescape"))]
    for rel, data in kept:
        (pathlib.Path(repo) / rel).write_bytes(data)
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
    if os.name != "nt":
        assert csh.stat().st_mode & 0o111                               # checkout kept it
    cbin.write_bytes(b"clobbered\xff")
    os.unlink(csh)
    for rel, _data in kept:
        (pathlib.Path(dest) / rel).write_bytes(b"tampered")
    after_tree = gitops.snapshot(git, dest, base, idx)
    findings = gitops.enforce_ownership(git, dest, api, p, before_tree, after_tree,
                                        base, base)
    expected = [("src/ui/bin.dat", "out_of_scope"), ("src/ui/run.sh", "out_of_scope")]
    expected += [(rel, "out_of_scope") for rel, _data in kept]
    assert [(f.path, f.kind) for f in findings] == sorted(expected)
    assert cbin.read_bytes() == b"raw\xff\xfe no newline"
    assert csh.read_bytes() == b"#!/bin/sh\necho hi"
    for rel, data in kept:
        assert (pathlib.Path(dest) / rel).read_bytes() == data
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


def test_hand_over_copies_only_owner_paths(tmp_path, git, repo, hooks_dir):
    """hand_over mirrors one owner's paths from its clone into another part's clone:
    a changed owner file is written, a deleted owner file is removed in the
    destination, and a changed NON-owner file is never copied (the destination's own
    edit under that path stays). The return value is exactly the owner paths whose
    bytes or presence changed."""
    p = _two_part_plan()                            # api owns src/api/, ui owns src/ui/
    _commit_file(hooks_dir, repo, "src/api/extra.py", "EXTRA = 1\n")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    (c_src / "src" / "api" / "a.py").write_text("ALPHA = 99\n", encoding="utf-8")
    os.unlink(c_src / "src" / "api" / "extra.py")                   # owner deletion
    (c_src / "src" / "ui" / "x.py").write_text("X = 666\n", encoding="utf-8")
    (c_dst / "src" / "ui" / "x.py").write_text("MINE = 1\n", encoding="utf-8")
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/a.py", "src/api/extra.py"]
    assert (c_dst / "src" / "api" / "a.py").read_text(encoding="utf-8") == "ALPHA = 99\n"
    assert not (c_dst / "src" / "api" / "extra.py").exists()
    # the non-owner path is never touched: the dst keeps its own edit, and the
    # source's ui change is not copied either
    assert (c_dst / "src" / "ui" / "x.py").read_text(encoding="utf-8") == "MINE = 1\n"
    # idempotent: a second hand-over with nothing changed returns no paths
    assert gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index")) == []


@needs_symlink
def test_hand_over_symlink_and_added_file(tmp_path, git, repo, hooks_dir):
    """Edge shapes of the copy: an owner path present only in the source appears in
    the destination, and a mode-120000 entry is recreated as a symlink (its target
    is a string, the link itself is never followed -- writing through a followed
    escaping link would be the disaster the whole restore path avoids)."""
    p = _two_part_plan()
    link_target = tmp_path / "outside.txt"
    link_target.write_text("keep\n", encoding="utf-8")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    (c_src / "src" / "api" / "added.py").write_text("NEW = 1\n", encoding="utf-8")
    os.symlink(str(link_target), str(c_src / "src" / "api" / "alias"))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/added.py", "src/api/alias"]
    assert (c_dst / "src" / "api" / "added.py").read_text(encoding="utf-8") == "NEW = 1\n"
    alias = c_dst / "src" / "api" / "alias"
    assert alias.is_symlink() and os.readlink(alias) == str(link_target)
    # the destination's copy is a link, not the bytes it points at
    assert link_target.read_text(encoding="utf-8") == "keep\n"
    # deleting the source symlink removes it in the destination too
    os.unlink(c_src / "src" / "api" / "alias")
    assert gitops.hand_over(git, src, dst, p, "api",
                            str(tmp_path / "alt.index")) == ["src/api/alias"]
    assert not alias.is_symlink() and not alias.exists()


def test_hand_over_deletes_dst_only_owner_file(tmp_path, git, repo, hooks_dir):
    """A file the destination holds under the owner's paths (it was not in the base
    and the owner never had it) is removed: the snapshot is authoritative for what
    the owner owns, and the requester's own paths are still untouched."""
    p = _two_part_plan()
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    stray = tmp_path / "dst_clone" / "src" / "api" / "stray.py"
    stray.write_text("S = 1\n", encoding="utf-8")           # dst-only owner-path file
    own = tmp_path / "dst_clone" / "src" / "ui" / "own.py"
    own.write_text("OWN = 1\n", encoding="utf-8")           # dst's own untracked file
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/stray.py"]
    assert not stray.exists()
    assert own.read_text(encoding="utf-8") == "OWN = 1\n"


def test_hand_over_non_utf8_and_odd_names(tmp_path, git, repo, hooks_dir):
    """Names are bytes, not text, on both sides of the copy: a non-UTF-8 name (and
    glob characters a pathspec would eat) under the owner's paths crosses IN, and a
    non-UTF-8 stray under them is removed -- the surrogate-escaped walk name and the
    git-decoded tree name are the same string, and every blob read goes by sha, so a
    name that is not valid UTF-8 changes nothing about the mirror. APFS refuses
    names that are not valid UTF-8 (EILSEQ) and Windows the undecodable byte
    outright, so where the probe cannot be planted the test skips."""
    for raw in (b"weird_\xff_and [x].py", b"gone_\xfe.py"):
        if not odd_names_supported(tmp_path, raw):
            pytest.skip("the filesystem refuses the non-UTF-8 name %r (macOS APFS "
                        "gives EILSEQ; Windows, an illegal-character error)" % raw)
    p = _two_part_plan()
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    name_in = os.fsdecode(b"weird_\xff_and [x].py")
    (c_src / "src" / "api" / name_in).write_text("W = 1\n", encoding="utf-8")
    name_stray = os.fsdecode(b"gone_\xfe.py")
    stray = c_dst / "src" / "api" / name_stray
    stray.write_text("S = 1\n", encoding="utf-8")
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == sorted(["src/api/" + name_in, "src/api/" + name_stray])
    assert (c_dst / "src" / "api" / name_in).read_text(encoding="utf-8") == "W = 1\n"
    assert not stray.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows files carry no exec bit")
def test_hand_over_exec_bit_only_change(tmp_path, git, repo, hooks_dir):
    """Bytes alone are not the entry: a destination file holding the owner's exact
    bytes but missing the snapshot's exec bit IS a change hand_over must make -- and
    name in its return, where a git-tree comparison (which normalizes group bits)
    and the byte-only eye would both call it unchanged."""
    p = _two_part_plan()
    _commit_file(hooks_dir, repo, "src/api/run.sh", "#!/bin/sh\necho 1\n")
    _git(hooks_dir, repo, "update-index", "--chmod=+x", "src/api/run.sh")
    _git(hooks_dir, repo, "commit", "-q", "-m", "exec bit")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    run_sh = tmp_path / "dst_clone" / "src" / "api" / "run.sh"
    os.chmod(str(run_sh), 0o644)                      # same bytes, lost exec bit
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/run.sh"]
    assert os.stat(str(run_sh)).st_mode & 0o755 == 0o755
    assert gitops.hand_over(git, src, dst, p, "api",
                            str(tmp_path / "alt.index")) == []


@needs_symlink
def test_hand_over_replaces_wrong_kind_leaf(tmp_path, git, repo, hooks_dir):
    """A dst entry of the wrong KIND for the snapshot leaf is never "identical",
    whatever its content reads as: a regular file holding a symlink's target text
    becomes the symlink, and a symlink standing on a regular file's path becomes
    the file. Both count as changes."""
    p = _two_part_plan()
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    os.symlink("elsewhere", str(c_src / "src" / "api" / "link"))
    (c_src / "src" / "api" / "plain.py").write_text("P = 1\n", encoding="utf-8")
    (c_dst / "src" / "api" / "link").write_text("elsewhere", encoding="utf-8")
    os.symlink("nowhere", str(c_dst / "src" / "api" / "plain.py"))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/link", "src/api/plain.py"]
    link = c_dst / "src" / "api" / "link"
    assert link.is_symlink() and os.readlink(str(link)) == "elsewhere"
    plain = c_dst / "src" / "api" / "plain.py"
    assert not plain.is_symlink()
    assert plain.read_text(encoding="utf-8") == "P = 1\n"


@needs_symlink
def test_hand_over_replaces_stray_symlink_dir(tmp_path, git, repo, hooks_dir):
    """A symlink squatting on a directory slot under the owner's paths in the
    destination: the copy never descends it and never touches what it points at --
    the link itself is what the snapshot does not have, so it is _clear'ed (its
    removal counts as a presence change), and the owner's real file lands after."""
    p = _two_part_plan()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep\n", encoding="utf-8")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    (c_src / "src" / "api" / "deep").mkdir()
    (c_src / "src" / "api" / "deep" / "f.py").write_text("D = 1\n", encoding="utf-8")
    os.symlink(str(outside), str(c_dst / "src" / "api" / "deep"))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/deep", "src/api/deep/f.py"]
    deep = c_dst / "src" / "api" / "deep"
    assert deep.is_dir() and not deep.is_symlink()
    assert (deep / "f.py").read_text(encoding="utf-8") == "D = 1\n"
    # what the stray link pointed at is untouched: the copy never wrote through it
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep\n"
    assert sorted(os.listdir(outside)) == ["precious.txt"]


@needs_symlink
def test_hand_over_never_acts_through_symlinked_ancestor(tmp_path, git, repo, hooks_dir):
    """A dst owner leaf whose ancestor directory is a symlink out of the clone: the
    copy may not read the leaf through the link, nor clear the file it points at --
    the ancestor itself is taken out first and the leaf is written for real, while
    what lives beyond the link stays exactly as it was."""
    p = _plan(("api", "lib/x.py"), ("ui", "src/ui/"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_bytes(b"OUTSIDE = 666\n")   # not the owner's bytes
    _commit_file(hooks_dir, repo, "lib/x.py", "LIB = 1\n")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_dst = tmp_path / "dst_clone"
    lib = c_dst / "lib"
    shutil.rmtree(str(lib))                              # dst's lib dir became a link
    os.symlink(str(outside), str(lib))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert (outside / "x.py").read_bytes() == b"OUTSIDE = 666\n"   # read/cleared never
    assert lib.is_dir() and not lib.is_symlink()
    assert (lib / "x.py").read_bytes() == b"LIB = 1\n"             # the owner's bytes
    assert paths == ["lib/x.py"]


@needs_symlink
def test_hand_over_stray_under_owned_symlinked_ancestor(tmp_path, git, repo, hooks_dir):
    """A tracked owner file whose ancestor directory in dst_clone has become a
    symlink: the leaf git lists from the index lives beyond the link, so the stray
    pass may not unlink it -- it clears the owner's own symlinked ancestor instead
    and leaves the leaf alone. What lies outside dst_clone keeps its bytes."""
    p = _plan(("api", "lib/"), ("ui", "src/ui/"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.py").write_bytes(b"OUTSIDE = 1\n")
    _commit_file(hooks_dir, repo, "lib/keep.py", "KEEP = 1\n")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    os.unlink(tmp_path / "src_clone" / "lib" / "keep.py")    # the owner deleted it
    c_dst = tmp_path / "dst_clone"
    shutil.rmtree(c_dst / "lib")
    os.symlink(str(outside), str(c_dst / "lib"))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["lib"]                                          # the ancestor went
    assert not os.path.lexists(c_dst / "lib")                        # as a symlink
    assert (outside / "keep.py").read_bytes() == b"OUTSIDE = 1\n"    # beyond: intact


@needs_symlink
def test_hand_over_leaves_unowned_symlinked_ancestor_alone(tmp_path, git, repo, hooks_dir):
    """The same blocked stray under an ancestor the plan does not give the owner:
    nothing is cleared at all -- neither the file beyond the link nor the link --
    and the hand-over reports no change."""
    p = _plan(("api", "lib/keep.py"), ("ui", "src/ui/"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.py").write_bytes(b"OUTSIDE = 1\n")
    _commit_file(hooks_dir, repo, "lib/keep.py", "KEEP = 1\n")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    os.unlink(tmp_path / "src_clone" / "lib" / "keep.py")
    c_dst = tmp_path / "dst_clone"
    shutil.rmtree(c_dst / "lib")
    os.symlink(str(outside), str(c_dst / "lib"))
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == []
    assert (c_dst / "lib").is_symlink()
    assert (outside / "keep.py").read_bytes() == b"OUTSIDE = 1\n"


def test_hand_over_keeps_ignored_files(tmp_path, git, repo, hooks_dir):
    """Ignored files are neither copied nor deleted: the stray set is what git lists
    in dst_clone as tracked or untracked-but-not-ignored, minus the snapshot -- so a
    requester's installed dependencies under the owner's paths (web/node_modules,
    .gitignore'd) survive the hand-over untouched, while a tracked file the owner's
    snapshot lacks still goes."""
    p = _plan(("web", "web/"), ("api", "src/api/"))
    _commit_file(hooks_dir, repo, "web/old.py", "OLD = 1\n")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    for clone in (c_src, c_dst):
        with open(clone / ".gitignore", "a", encoding="utf-8") as fh:
            fh.write("node_modules/\n")
    dep = c_dst / "web" / "node_modules" / "pkg"
    dep.mkdir(parents=True)
    (dep / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    other = c_src / "web" / "node_modules" / "pkg"       # ignored in the source too
    other.mkdir(parents=True)
    (other / "index.js").write_text("module.exports = 2\n", encoding="utf-8")
    os.unlink(c_src / "web" / "old.py")                   # the owner deleted it
    paths = gitops.hand_over(git, src, dst, p, "web", str(tmp_path / "alt.index"))
    assert paths == ["web/old.py"]                       # the ignored file is not named
    assert (dep / "index.js").read_text(encoding="utf-8") == "module.exports = 1\n"
    assert not (c_dst / "web" / "old.py").exists()       # the tracked stray went


def test_hand_over_binary_spacey_and_prefix_boundary(tmp_path, git, repo, hooks_dir):
    """Edges of the copy: non-UTF-8 bytes travel untouched, a path with spaces is a
    single path, and ownership matching stays at '/' boundaries -- a file named
    like an owned directory but not under it is nobody's and never crosses."""
    p = _two_part_plan()
    _commit_file(hooks_dir, repo, "src/api/with space.py", "SP = 1\n")
    (tmp_path / "repo").joinpath("src", "apifoo.py").write_text("F = 1\n",
                                                                encoding="utf-8")
    _git(hooks_dir, repo, "add", "-A")
    _git(hooks_dir, repo, "commit", "-q", "-m", "boundary files")
    src = str(tmp_path / "src_clone")
    dst = str(tmp_path / "dst_clone")
    gitops.make_clone(git, repo, src)
    gitops.make_clone(git, repo, dst)
    c_src, c_dst = tmp_path / "src_clone", tmp_path / "dst_clone"
    (c_src / "src" / "api" / "blob.bin").write_bytes(b"\xff\xfe\x00bin\x00\n")
    (c_src / "src" / "api" / "with space.py").write_text("SP = 2\n", encoding="utf-8")
    (c_src / "src" / "apifoo.py").write_text("NOT MINE\n", encoding="utf-8")
    (c_dst / "src" / "apifoo.py").write_text("dst's own\n", encoding="utf-8")
    paths = gitops.hand_over(git, src, dst, p, "api", str(tmp_path / "alt.index"))
    assert paths == ["src/api/blob.bin", "src/api/with space.py"]
    assert (c_dst / "src" / "api" / "blob.bin").read_bytes() == b"\xff\xfe\x00bin\x00\n"
    assert (c_dst / "src" / "api" / "with space.py").read_text(
        encoding="utf-8") == "SP = 2\n"
    # the near-miss path is unowned: neither file moved, dst kept its own edit
    assert (c_dst / "src" / "apifoo.py").read_text(encoding="utf-8") == "dst's own\n"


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


# ------------------------------------------------------------------ Windows behaviour
def test_rmtree_clears_read_only_files_and_reports_survivors(tmp_path, monkeypatch):
    # git's object files are read-only on Windows: plain shutil.rmtree fails there
    d = tmp_path / "clone" / ".git" / "objects" / "ab"
    d.mkdir(parents=True)
    f = d / "cdef"
    f.write_bytes(b"x")
    os.chmod(f, stat.S_IREAD)
    gitops.rmtree(str(tmp_path / "clone"))
    assert not (tmp_path / "clone").exists()
    # a delete that leaves something behind is an error, never a silent "removed"
    (tmp_path / "kept").mkdir()
    monkeypatch.setattr(gitops.sandbox, "_rmtree", lambda path: None)
    with pytest.raises(OSError):
        gitops.rmtree(str(tmp_path / "kept"))


def test_symlink_entry_without_the_privilege(tmp_path, monkeypatch):
    # Windows without Developer Mode cannot create symlinks: the entry is written as
    # a plain file holding the link text (Git for Windows' core.symlinks=false), and
    # reads as identical afterwards. POSIX keeps refusing loudly.
    def no_symlink(*a, **k):
        raise OSError(1314, "A required privilege is not held by the client")
    monkeypatch.setattr(os, "symlink", no_symlink)
    full = str(tmp_path / "link")
    if os.name != "nt":
        with pytest.raises(OSError):
            gitops._write_link(b"target.txt", full)
        return
    gitops._write_link(b"target.txt", full)
    with open(full, "rb") as fh:
        assert fh.read() == b"target.txt"
    assert gitops._identical(full, "120000", b"target.txt")
    assert not gitops._identical(full, "120000", b"other.txt")
