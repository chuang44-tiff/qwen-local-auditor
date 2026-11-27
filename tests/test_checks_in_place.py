"""checks.run_checks with worktree= -- checks run IN PLACE, no nested worktree.

A prepared worktree is the right defense against a test with side effects, but it is
built from what git can see: a file kept out by .git/info/exclude (the judge's
tests/judge/ is the case that matters) never appears in it, and the checks that must
run those files would run nothing. worktree=<clone> skips prepare/remove entirely:
test items go through run_tests with source=worktree=<clone>, cmd items run in the
clone. With worktree=None the old path is byte-for-byte the old path: one prepared
worktree per call, prepared once and removed once, whatever the items."""
import subprocess
import sys

import pytest

from lib import checks, taskfile, testrun

PY = sys.executable.replace("\\", "/")
PYTEST_CMD = "%s -m pytest -q" % PY

JUDGE_FILE = "def test_x():\n    assert True\n"
JUDGE_Y_FILE = "def test_y():\n    assert 'y'\n"
OK_FILE = "def test_ok():\n    return\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A real git repo: one tracked test, one test under tests/judge/ that the
    repo's .git/info/exclude hides from git (and so from any prepared worktree)."""
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / "wts"))
    r = tmp_path / "r"
    (r / "tests" / "judge").mkdir(parents=True)
    (r / "tests" / "test_ok.py").write_text(OK_FILE, encoding="utf-8", newline="\n")
    (r / "tests" / "judge" / "test_x.py").write_text(JUDGE_FILE, encoding="utf-8",
                                                     newline="\n")
    (r / "tests" / "judge" / "test_y.py").write_text(JUDGE_Y_FILE, encoding="utf-8",
                                                     newline="\n")
    for a in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    with (r / ".git" / "info" / "exclude").open("a", encoding="utf-8") as fh:
        fh.write("tests/judge/\n")
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "i"], check=True, capture_output=True)
    return r


def _count_worktree_ops(monkeypatch):
    """prepare/remove_worktree wrapped so every call is counted, delegating to the
    real ones so the runs stay real."""
    counts = {"prepare": 0, "remove": 0}
    real_prepare, real_remove = testrun.prepare, testrun.remove_worktree

    def prepare(r):
        counts["prepare"] += 1
        return real_prepare(r)

    def remove(r, d):
        counts["remove"] += 1
        return real_remove(r, d)

    monkeypatch.setattr(testrun, "prepare", prepare)
    monkeypatch.setattr(testrun, "remove_worktree", remove)
    return counts


def test_run_checks_in_place_sees_excluded_files(repo):
    # the premise: git cannot see the file at all -- not tracked, not even as an
    # untracked other (the info/exclude line is what hides it), so no worktree
    # prepared from HEAD and synced from the tree can ever hold it
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True,
                             text=True, check=True).stdout.split()
    assert "tests/judge/test_x.py" not in tracked
    others = subprocess.run(["git", "-C", str(repo), "ls-files", "--others",
                             "--exclude-standard"], capture_output=True, text=True,
                            check=True).stdout.split()
    assert "tests/judge/test_x.py" not in others
    lines = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()
    assert "tests/judge/" in lines
    t = taskfile.parse("- [ ] judge file runs in place -- check: test tests/judge/test_x.py\n")
    res = checks.run_checks(t.items, str(repo), test_cmd=PYTEST_CMD, timeout=60,
                            worktree=str(repo))
    assert [r.status for r in res] == ["PASS"], res[0].evidence


def test_run_checks_default_unchanged(repo, monkeypatch):
    counts = _count_worktree_ops(monkeypatch)
    t = taskfile.parse("- [ ] tracked test -- check: test tests/test_ok.py\n")
    res = checks.run_checks(t.items, str(repo), test_cmd=PYTEST_CMD, timeout=60)
    assert [r.status for r in res] == ["PASS"], res[0].evidence
    assert counts == {"prepare": 1, "remove": 1}


def test_run_checks_in_place_never_prepares(repo, monkeypatch):
    counts = _count_worktree_ops(monkeypatch)
    t = taskfile.parse("- [ ] judge file -- check: test tests/judge/test_x.py\n")
    res = checks.run_checks(t.items, str(repo), test_cmd=PYTEST_CMD, timeout=60,
                            worktree=str(repo))
    assert [r.status for r in res] == ["PASS"], res[0].evidence
    assert counts == {"prepare": 0, "remove": 0}


def test_run_checks_default_misses_excluded_files(repo, monkeypatch):
    """The negative control for the feature: without worktree= the same excluded
    file is simply not there, and the item fails -- which is what in place is for."""
    counts = _count_worktree_ops(monkeypatch)
    t = taskfile.parse("- [ ] judge file -- check: test tests/judge/test_x.py\n")
    res = checks.run_checks(t.items, str(repo), test_cmd=PYTEST_CMD, timeout=60)
    assert [r.status for r in res] == ["FAIL"], res[0].evidence
    assert counts == {"prepare": 1, "remove": 1}


def test_run_checks_in_place_multiple_items(repo, monkeypatch):
    """Several items in one in-place call: both excluded judge files run (two separate
    run_tests passes, no prepare between them), the cmd item lands in the worktree,
    and the unchecked item stays UNVERIFIED."""
    counts = _count_worktree_ops(monkeypatch)
    t = taskfile.parse(
        "- [ ] x -- check: test tests/judge/test_x.py\n"
        "- [ ] y -- check: test tests/judge/test_y.py\n"
        "- [ ] m -- check: cmd %s -c \"open('multi.marker', 'w').close()\"\n"
        "- [ ] n -- check: none\n" % PY)
    res = checks.run_checks(t.items, str(repo), test_cmd=PYTEST_CMD, timeout=60,
                            worktree=str(repo))
    assert [r.status for r in res] == ["PASS", "PASS", "PASS", "UNVERIFIED"], \
        [r.evidence for r in res]
    assert counts == {"prepare": 0, "remove": 0}
    assert (repo / "multi.marker").is_file()


def test_run_checks_in_place_cmd_runs_in_worktree(repo):
    """cmd items follow the worktree too: repo= points at an unrelated directory and
    the marker may only appear under the worktree."""
    t = taskfile.parse('- [ ] marker lands in the worktree -- check: cmd %s '
                       '-c "open(\'wm.txt\', \'w\').close()"\n' % PY)
    elsewhere = repo.parent / "elsewhere"
    elsewhere.mkdir()
    res = checks.run_checks(t.items, str(elsewhere), test_cmd=PYTEST_CMD, timeout=60,
                            worktree=str(repo))
    assert [r.status for r in res] == ["PASS"], res[0].evidence
    assert (repo / "wm.txt").is_file()
    assert not (elsewhere / "wm.txt").exists()
