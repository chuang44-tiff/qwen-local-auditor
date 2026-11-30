"""The judge's admission gate, store and restore, exercised against real git and real
pytest in tmp_path.

The clone is a real repository with tests/judge/ kept out of git by .git/info/exclude
(just as gitops.make_clone arranges); candidates are written under
<cand_dir>/tests/judge/<part_id>/ and admitted only on proof they fail first. The
store lives under a separate part_dir, so its state can be reloaded (and dropped on)
while the clone stays put."""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

from lib import checks, taskfile, testrun
from lib.team import judge, plan
from team_fixtures import odd_names_supported

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PY = sys.executable.replace("\\", "/")
PYTEST_CMD = "%s -m pytest -q" % PY
CHECK_CMD = "%s check.py" % PY

FAILING = "def test_fail():\n    assert 1 == 2\n"
FAILING2 = "def test_fail_two():\n    assert 'a' == 'b'\n"
FAILING3 = "def test_fail_three():\n    assert [] == [1]\n"
PASSING = "def test_pass():\n    return\n"

# The decorator sits on its own line with real newlines (not \n escapes) so this file
# does not carry a token that reads as an e-mail address to the hygiene scan.
SKIP_CANDIDATE = """import pytest


@pytest.mark.skip(reason="base is green")
def test_s():
    pass
"""


def _git(hooks_dir, cwd, *args):
    """One fixture git command: fixed identity, no signing, hooks pinned to an empty
    dir, so the setup never leans on the machine's gitconfig."""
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
def clone(tmp_path, hooks_dir, monkeypatch):
    """The part's clone: a real git repo at one commit, with the judge's directory
    excluded so files written there stay outside every snapshot."""
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / "wts"))
    top = tmp_path / "clone"
    (top / "src").mkdir(parents=True)
    (top / "src" / "api.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _git(hooks_dir, top, "init", "-q")
    _git(hooks_dir, top, "add", "-A")
    _git(hooks_dir, top, "commit", "-qm", "base")
    (top / ".git" / "info" / "exclude").write_text("tests/judge/\n", encoding="utf-8",
                                                   newline="\n")
    return str(top)


@pytest.fixture
def part_dir(tmp_path):
    d = tmp_path / "parts" / "api"
    d.mkdir(parents=True)
    return d


@pytest.fixture
def cand_dir(tmp_path):
    d = tmp_path / "cand"
    d.mkdir()
    return d


@pytest.fixture
def reports_dir(tmp_path):
    d = tmp_path / "junit"
    d.mkdir()
    return d


def _cand(cand_dir, rel, text):
    path = pathlib.Path(str(cand_dir)) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _admit(store, clone, cand_dir, reports_dir, test_cmd=PYTEST_CMD):
    return judge.admit(store, clone, str(cand_dir), test_cmd, 60, str(reports_dir))


def _judge_dir(clone, part_id):
    return pathlib.Path(clone) / "tests" / "judge" / part_id


def _merged_repo(tmp_path, hooks_dir, name):
    """A committed git repo holding nothing but a .gitignore: the tree two parts'
    judge files are restored into for one pytest run."""
    top = tmp_path / name
    top.mkdir(parents=True)
    (top / ".gitignore").write_text("__pycache__/\n", encoding="utf-8", newline="\n")
    _git(hooks_dir, top, "init", "-q")
    _git(hooks_dir, top, "add", "-A")
    _git(hooks_dir, top, "commit", "-qm", "base")
    return str(top)


def _restore_first(store_dir, part_id, name, body, tree):
    """One part's store with a single admitted judge test at its first number -- what a
    finished judge turn leaves -- restored into `tree` under `name`."""
    data = body.encode("utf-8")
    store = judge.JudgeStore(str(store_dir), part_id)
    store.record(1, name, hashlib.sha256(data).hexdigest(), data)
    store.restore_into(tree)


def _pytest_in(tree):
    """`python3 -m pytest -q` run in the tree as its own process, the way the merged
    tree's whole-suite check runs it: default import mode, no options of ours."""
    p = subprocess.run([PY, "-m", "pytest", "-q"], cwd=tree, stdin=subprocess.DEVNULL,
                       capture_output=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def test_judge_file_name_carries_the_part_id():
    """The staged and stored name holds the part: two parts that each admit a first
    judge test must not hand the merged tree two files called test_j1.py. The part id
    spells its hyphens as underscores -- a one-to-one map under the part-id shape
    ^[a-z][a-z0-9-]{0,23}$ -- and the result is still a plain test_*.py the candidate
    gate accepts, so only the basename changes."""
    assert judge.judge_file_name("graph", 1) == "test_graph_j1.py"
    assert judge.judge_file_name("src-api", 3) == "test_src_api_j3.py"
    assert judge.judge_file_name("a", 12) == "test_a_j12.py"
    assert judge.judge_file_name("a-b-c", 1) == "test_a_b_c_j1.py"
    # two parts one digit apart, and one hyphen apart, keep distinct first files
    assert judge.judge_file_name("api", 1) != judge.judge_file_name("api2", 1)
    assert judge.judge_file_name("src-api", 1) != judge.judge_file_name("srcapi", 1)
    # why the rewrite cannot fuse two ids into one stem: a legal id never holds an
    # underscore, so "_" in a stem can only have come from a "-"
    assert not plan.PART_ID.match("src_api")
    assert all(plan.PART_ID.match(pid) for pid in
               ("graph", "src-api", "a", "api2", "srcapi", "a-b-c"))


def test_admission_stages_under_the_part_name(clone, part_dir, cand_dir, reports_dir):
    """The gate stages, and the store keeps, the candidate under the part's own name:
    a hyphenated part admits its first judge test as
    tests/judge/src-api/test_src_api_j1.py -- the id it is known by stays src-api.j1."""
    _cand(cand_dir, "tests/judge/src-api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "src-api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert [a.check_id for a in res] == ["src-api.j1"]
    assert res[0].admitted
    staged = _judge_dir(clone, "src-api") / "test_src_api_j1.py"
    assert staged.is_file() and staged.read_text(encoding="utf-8") == FAILING
    assert [os.path.basename(p) for _, p in store.active()] == ["test_src_api_j1.py"]


def test_failing_candidate_admitted(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert len(res) == 1
    a = res[0]
    assert (a.check_id, a.file, a.admitted, a.exit_code_only) == (
        "api.j1", "tests/judge/api/test_fail.py", True, False)
    assert a.why
    active = store.active()
    assert len(active) == 1 and active[0][0] == "api.j1"
    assert os.path.isfile(active[0][1])
    staged = _judge_dir(clone, "api") / "test_api_j1.py"
    assert staged.is_file() and staged.read_text(encoding="utf-8") == FAILING
    # the admitted file is what checks.run_checks(worktree=) will run -- and it fails
    t = taskfile.parse("- [ ] judge test fails before the work "
                       "-- check: test tests/judge/api/test_api_j1.py\n")
    res2 = checks.run_checks(t.items, clone, test_cmd=PYTEST_CMD, timeout=60,
                             worktree=clone)
    assert [r.status for r in res2] == ["FAIL"], res2[0].evidence


def test_passing_candidate_not_admitted(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_pass.py", PASSING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    a = res[0]
    assert not a.admitted and a.check_id == ""
    assert "passed" in a.why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


@pytest.mark.parametrize("body", [
    "def broken(:\n    pass\n",                # a syntax error in the file itself
    "import qla_no_such_module_xyz\n",         # an ImportError at module top
])
def test_collection_error_not_admitted(clone, part_dir, cand_dir, reports_dir, body):
    _cand(cand_dir, "tests/judge/api/test_broken.py", body)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    a = res[0]
    assert not a.admitted and a.check_id == ""
    assert "error" in a.why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


def test_skipped_not_admitted(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_skip.py", SKIP_CANDIDATE)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    a = res[0]
    assert not a.admitted and "skipped" in a.why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()


@pytest.mark.parametrize("want,expected", [(1, True), (2, False)])
def test_non_pytest_exit_code_fallback(clone, part_dir, cand_dir, reports_dir,
                                       want, expected):
    """Without pytest the exit code is the whole verdict: 1 exactly is a failing
    check (and is flagged exit_code_only), anything else than 0 or 1 is an error."""
    c = pathlib.Path(clone)
    (c / "check.py").write_text(
        "import sys\n"
        "code = int(open('rc.txt').read().strip())\n"
        "open('argv.txt', 'w').write('\\n'.join(sys.argv[1:]))\n"
        "sys.exit(code)\n", encoding="utf-8", newline="\n")
    (c / "rc.txt").write_text("%d\n" % want, encoding="utf-8", newline="\n")
    _cand(cand_dir, "tests/judge/api/probe.py", "PLACEHOLDER = 1\n")
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir, test_cmd=CHECK_CMD)
    a = res[0]
    assert a.admitted is expected
    assert a.exit_code_only is expected
    assert a.file == "tests/judge/api/probe.py"
    if expected:
        assert a.check_id == "api.j1"
        assert [x[0] for x in store.active()] == ["api.j1"]
    else:
        assert a.check_id == "" and "error" in a.why
        assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    # the run got exactly build_argv's argv: the command plus the staged path
    recorded = (c / "argv.txt").read_text(encoding="utf-8").splitlines()
    assert recorded == testrun.build_argv(CHECK_CMD,
                                         ["tests/judge/api/test_api_j1.py"])[2:]


def test_dropped_hash_never_readmitted(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert res[0].admitted
    store.drop("api.j1", "the judge changed their mind")
    assert store.active() == []
    res2 = _admit(store, clone, cand_dir, reports_dir)      # same bytes, same file
    assert not res2[0].admitted and "already" in res2[0].why
    assert res2[0].check_id == ""
    # other bytes still pass, and the dropped number does not come back
    _cand(cand_dir, "tests/judge/api/test_fail2.py", FAILING2)
    res3 = _admit(store, clone, cand_dir, reports_dir)
    by_file = {a.file: a for a in res3}
    assert not by_file["tests/judge/api/test_fail.py"].admitted
    b = by_file["tests/judge/api/test_fail2.py"]
    assert b.admitted and b.check_id == "api.j2"
    names = sorted(p.name for p in _judge_dir(clone, "api").iterdir()
                   if p.name != "__pycache__")              # runner debris is not a store file
    assert names == ["test_api_j2.py"]                       # j1's file is not revived


def test_restore_into_replaces_wholesale(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    _cand(cand_dir, "tests/judge/api/test_fail2.py", FAILING2)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert [a.check_id for a in res] == ["api.j1", "api.j2"]
    api = _judge_dir(clone, "api")
    (api / "stale.py").write_text("stale\n", encoding="utf-8", newline="\n")
    (api / "test_api_j1.py").unlink()                        # tampered with in place
    store.restore_into(clone)
    assert sorted(p.name for p in api.iterdir()) == ["test_api_j1.py", "test_api_j2.py"]
    assert (api / "test_api_j1.py").read_text(encoding="utf-8") == FAILING
    assert (api / "test_api_j2.py").read_text(encoding="utf-8") == FAILING2
    # and on a clone that has never seen the directory at all
    shutil.rmtree(str(api))
    store.restore_into(clone)
    assert sorted(p.name for p in api.iterdir()) == ["test_api_j1.py", "test_api_j2.py"]


def test_two_parts_first_judge_tests_collect_together(tmp_path, hooks_dir):
    """The regression the part-carried name exists for: two parts' first judge tests,
    each restored by its own store, sit side by side in ONE tree under
    tests/judge/<part_id>/, and a plain `python3 -m pytest -q` there -- the merged
    tree's whole-suite check -- collects and passes both. Under the old name the two
    files shared a basename and pytest's default (prepend) import mode stopped the
    whole collection with "import file mismatch": that is the control run here too."""
    graph, recipe = "def test_graph():\n    assert True\n", "def test_recipe():\n    assert 1\n"
    tree = _merged_repo(tmp_path, hooks_dir, "merged")
    _restore_first(tmp_path / "parts" / "graph", "graph",
                   judge.judge_file_name("graph", 1), graph, tree)
    _restore_first(tmp_path / "parts" / "recipe", "recipe",
                   judge.judge_file_name("recipe", 1), recipe, tree)
    assert sorted(p.name for p in pathlib.Path(tree, "tests/judge/graph").iterdir()) \
        == ["test_graph_j1.py"]
    assert sorted(p.name for p in pathlib.Path(tree, "tests/judge/recipe").iterdir()) \
        == ["test_recipe_j1.py"]
    rc, out = _pytest_in(tree)
    assert rc == 0, out
    assert "2 passed" in out, out
    assert "import file mismatch" not in out
    # the control: the same two tests under the name an older run gave them, in a tree
    # of their own -- one basename, one collection error, nothing collected
    old = _merged_repo(tmp_path, hooks_dir, "old-merged")
    _restore_first(tmp_path / "old-parts" / "graph", "graph", "test_j1.py", graph, old)
    _restore_first(tmp_path / "old-parts" / "recipe", "recipe", "test_j1.py", recipe, old)
    rc2, out2 = _pytest_in(old)
    assert rc2 != 0 and "import file mismatch" in out2, out2


def test_old_index_names_still_restore(clone, part_dir, cand_dir, reports_dir):
    """An index written by an older run lists its entries under the bare
    test_j<n>.py: the store uses the recorded `file`, so restoring such a part hands
    back that name -- nothing on disk is renamed under it -- while a fresh admission
    of the same part takes the new part-carried name beside it."""
    body = "def test_old():\n    assert 1 == 2\n"
    store_dir = pathlib.Path(str(part_dir)) / "judge" / "store"
    store_dir.mkdir(parents=True)
    (store_dir / "test_j1.py").write_text(body, encoding="utf-8", newline="\n")
    (store_dir / "index.json").write_text(json.dumps({
        "next": 2, "dropped": [], "disputed": [],
        "active": [{"check_id": "api.j1", "file": "test_j1.py",
                    "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}],
    }), encoding="utf-8")
    store = judge.JudgeStore(str(part_dir), "api")
    assert [cid for cid, _ in store.active()] == ["api.j1"]
    store.restore_into(clone)
    api = _judge_dir(clone, "api")
    assert sorted(p.name for p in api.iterdir()) == ["test_j1.py"]
    assert (api / "test_j1.py").read_text(encoding="utf-8") == body
    # the stored bytes keep the name the index recorded them under
    assert sorted(p.name for p in store_dir.iterdir()) == ["index.json", "test_j1.py"]
    # and the part's next admission is named the way a judge test is named now
    _cand(cand_dir, "tests/judge/api/test_new.py", FAILING)
    res = _admit(store, clone, cand_dir, reports_dir)
    assert res[0].admitted and res[0].check_id == "api.j2"
    store.restore_into(clone)
    assert sorted(p.name for p in api.iterdir()) == ["test_api_j2.py", "test_j1.py"]


def test_numbering_continues(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_a.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res1 = _admit(store, clone, cand_dir, reports_dir)
    assert res1[0].check_id == "api.j1"
    _cand(cand_dir, "tests/judge/api/test_b.py", FAILING2)
    res2 = _admit(store, clone, cand_dir, reports_dir)
    b = next(a for a in res2 if a.file.endswith("test_b.py"))
    assert b.admitted and b.check_id == "api.j2"
    store.drop("api.j2", "flaky")
    _cand(cand_dir, "tests/judge/api/test_c.py", FAILING3)
    res3 = _admit(store, clone, cand_dir, reports_dir)
    c = next(a for a in res3 if a.file.endswith("test_c.py"))
    assert c.admitted and c.check_id == "api.j3"


def test_refused_candidate_still_spends_its_number(clone, part_dir, cand_dir, reports_dir):
    """Staging consumes the number: a candidate refused AFTER running (here: it
    passes) does not hand its number to the next one. The failing second candidate
    is admitted as api.j2 -- number 1 is issued exactly once."""
    _cand(cand_dir, "tests/judge/api/test_a.py", PASSING)
    _cand(cand_dir, "tests/judge/api/test_b.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    by_file = {a.file: a for a in res}
    assert not by_file["tests/judge/api/test_a.py"].admitted
    b = by_file["tests/judge/api/test_b.py"]
    assert b.admitted and b.check_id == "api.j2"
    assert [x[0] for x in store.active()] == ["api.j2"]
    names = sorted(p.name for p in _judge_dir(clone, "api").iterdir()
                   if p.name != "__pycache__")
    assert names == ["test_api_j2.py"]                   # refused j1's file is gone, not renamed


def test_store_survives_reload(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert res[0].check_id == "api.j1"
    assert (pathlib.Path(str(part_dir)) / "judge" / "store" / "index.json").is_file()
    store2 = judge.JudgeStore(str(part_dir), "api")
    assert store2.active() == store.active()                 # the same active list
    store2.drop("api.j1", "retired")                         # dropped through the reload
    store3 = judge.JudgeStore(str(part_dir), "api")
    assert store3.active() == []
    _cand(cand_dir, "tests/judge/api/test_b.py", FAILING2)
    res3 = _admit(store3, clone, cand_dir, reports_dir)
    by_file = {a.file: a for a in res3}
    assert "already" in by_file["tests/judge/api/test_fail.py"].why
    b = by_file["tests/judge/api/test_b.py"]
    assert b.admitted and b.check_id == "api.j2"             # numbering resumed too


def test_bad_name_ignored(clone, part_dir, cand_dir, reports_dir):
    _cand(cand_dir, "tests/judge/api/helper.py", "HELPER = 1\n")   # not test_*.py
    _cand(cand_dir, "tests/judge/api/.hidden", FAILING)            # a dotfile never runs
    _cand(cand_dir, "tests/judge/api/sub/test_deep.py", FAILING)   # not directly in the dir
    _cand(cand_dir, "top.py", "TOP = 1\n")                          # outside the part dir
    _cand(cand_dir, "tests/judge/ui/test_z.py", FAILING)            # another part's dir
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert [(a.file, a.admitted, a.why, a.exit_code_only) for a in res] == [
        ("tests/judge/api/.hidden", False, "bad name", False),
        ("tests/judge/api/helper.py", False, "bad name", False),
        ("tests/judge/api/sub/test_deep.py", False, "bad name", False),
        ("tests/judge/ui/test_z.py", False, "bad name", False),
        ("top.py", False, "bad name", False),
    ]
    assert store.active() == []
    assert not (pathlib.Path(clone) / "tests" / "judge").exists()  # nothing was staged


def test_empty_candidate_is_refused_as_error(clone, part_dir, cand_dir, reports_dir):
    """A zero-byte candidate collects nothing: the run has no testcase at all, and
    a test that never runs proves nothing -- refused with an error, nothing staged."""
    _cand(cand_dir, "tests/judge/api/test_empty.py", "")
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    a = res[0]
    assert not a.admitted and "error" in a.why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


def test_odd_candidate_names_round_trip(clone, part_dir, cand_dir, reports_dir):
    """Names the gate must not choke on: an undecodable name outside the part dir is
    reported verbatim as a bad name (no pytest ever sees it), and an undecodable name
    INSIDE it is hashed, staged, run and judged like any other -- pytest collects the
    file and the failing body earns admission (observed: api.j1, file stored intact;
    the bytes in the name survive the walk, the hash, the staging and the report).
    APFS refuses names that are not valid UTF-8 (EILSEQ) and Windows refuses the
    surrogate outright, so the test skips where the probe cannot be planted."""
    weird = "test_\udcff.py"                                        # invalid UTF-8 byte in the name
    stray = "junk_\udcff.dat"
    for name in (weird, stray):
        if not odd_names_supported(cand_dir, name.encode("utf-8", "surrogateescape")):
            pytest.skip("filesystem refuses the non-UTF-8 name %r (APFS gives "
                        "EILSEQ; Windows, an illegal-character error)" % name)
    (pathlib.Path(str(cand_dir)) / "tests" / "judge" / "api").mkdir(parents=True)
    (pathlib.Path(str(cand_dir)) / "tests" / "judge" / "api" / weird).write_bytes(
        FAILING.encode("utf-8"))
    (pathlib.Path(str(cand_dir)) / "junk_\udcff.dat").write_bytes(b"junk\n")
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    by_file = {a.file: a for a in res}
    stray = by_file["junk_\udcff.dat"]
    assert not stray.admitted and stray.why == "bad name"           # exact name round trip
    a = by_file["tests/judge/api/" + weird]
    assert a.admitted and a.check_id == "api.j1"
    assert (_judge_dir(clone, "api") / "test_api_j1.py").read_text(encoding="utf-8") == FAILING
    assert [x[0] for x in store.active()] == ["api.j1"]


def test_admit_interrupted_and_resumed(clone, part_dir, cand_dir, reports_dir, monkeypatch):
    """A run killed at the command (KeyboardInterrupt from _run) leaves the number
    spent (take_number persisted before staging) and a staged orphan; the resumed
    process (fresh store, same part_dir) must not reuse the number and restore_into
    must sweep the orphan -- the same file is then admitted as api.j2."""
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    real_run = testrun._run

    def dying_run(argv, cwd, timeout, label="test"):
        staged = _judge_dir(cwd, "api") / "test_api_j1.py"
        assert staged.is_file() and staged.read_text(encoding="utf-8") == FAILING
        raise KeyboardInterrupt                        # killed mid-command

    monkeypatch.setattr(testrun, "_run", dying_run)
    with pytest.raises(KeyboardInterrupt):
        _admit(store, clone, cand_dir, reports_dir)
    monkeypatch.setattr(testrun, "_run", real_run)
    assert store.active() == []                          # nothing recorded
    resumed = judge.JudgeStore(str(part_dir), "api")     # the restarted process
    res2 = judge.admit(resumed, clone, str(cand_dir), PYTEST_CMD, 60, str(reports_dir))
    a = res2[0]
    assert a.admitted and a.check_id == "api.j2"         # j1 stays spent, never re-handed
    names = sorted(p.name for p in _judge_dir(clone, "api").iterdir()
                   if p.name != "__pycache__")
    assert names == ["test_api_j2.py"]                   # the orphan is gone


def test_is_pytest():
    assert judge.is_pytest("python3 -m pytest -q")
    assert judge.is_pytest("pytest")
    assert judge.is_pytest(".venv/bin/pytest -x")
    assert judge.is_pytest(".venv/bin/my_pytest -x")      # a PATH ending in pytest counts
    assert not judge.is_pytest("notpytest")               # a bare word is pytest only itself
    assert not judge.is_pytest("run_pytest -q")
    assert not judge.is_pytest("python3 check.py")
    assert not judge.is_pytest("make test")
    assert not judge.is_pytest("")                        # nothing to split, nothing to run


def test_admit_sees_nothing_without_a_candidate_dir(clone, part_dir, tmp_path, reports_dir):
    """An absent cand_dir is an empty docket, not a crash: nothing seen, nothing run."""
    store = judge.JudgeStore(str(part_dir), "api")
    res = judge.admit(store, clone, str(tmp_path / "absent"), PYTEST_CMD, 60,
                      str(reports_dir))
    assert res == []
    assert store.active() == []


def test_non_utf8_candidate_is_refused_as_error(clone, part_dir, cand_dir, reports_dir):
    """Candidate bytes that never decode are read, hashed and run as bytes: pytest
    cannot even collect them, and the gate says error, not admitted."""
    p = pathlib.Path(str(cand_dir)) / "tests" / "judge" / "api" / "test_bytes.py"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"\xff\xfe\x00\x0b def test_x():\n")
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    assert res[0].file == "tests/judge/api/test_bytes.py"
    assert not res[0].admitted and "error" in res[0].why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


def test_timeout_is_not_admitted(clone, part_dir, cand_dir, reports_dir):
    """A run that has to be killed is refused with timeout in the reason (and a
    half-written junit report cannot override that)."""
    _cand(cand_dir, "tests/judge/api/test_sleep.py", "import time\ntime.sleep(30)\n")
    store = judge.JudgeStore(str(part_dir), "api")
    res = judge.admit(store, clone, str(cand_dir), PYTEST_CMD, 2, str(reports_dir))
    assert not res[0].admitted and "timeout" in res[0].why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


def test_corrupt_index_and_stray_tmp_file_start_fresh(part_dir, clone, cand_dir, reports_dir):
    """The index is the store's whole memory: a corrupt one reads as a fresh part (a
    writer killed before os.replace leaves the .tmp, never a half-written index)."""
    store_dir = pathlib.Path(str(part_dir)) / "judge" / "store"
    store_dir.mkdir(parents=True)
    (store_dir / "index.json").write_text("{ not json", encoding="utf-8")
    (store_dir / "index.stray.tmp").write_text("{}}", encoding="utf-8")
    store = judge.JudgeStore(str(part_dir), "api")
    assert store.active() == []
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    res = _admit(store, clone, cand_dir, reports_dir)
    assert res[0].admitted and res[0].check_id == "api.j1"
    assert judge.JudgeStore(str(part_dir), "api").active() == store.active()


def test_paths_with_spaces_everywhere(tmp_path, monkeypatch):
    """Every path the gate touches -- clone, cand_dir, part_dir, tmp_dir, the
    --junitxml file -- may hold spaces: argv is argv, no shell ever splits them."""
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / "w ts"))
    root = tmp_path / "a b"
    cl, cd, pd, rt = (root / "the clone", root / "the cand", root / "the part",
                      root / "the tmp")
    cl.mkdir(parents=True)
    (cl / "src.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    _cand(cd, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(pd), "api")
    res = judge.admit(store, str(cl), str(cd), PYTEST_CMD, 60, str(rt))
    assert res[0].admitted and res[0].check_id == "api.j1"
    staged = cl / "tests" / "judge" / "api" / "test_api_j1.py"
    assert staged.is_file() and staged.read_text(encoding="utf-8") == FAILING
    assert os.path.isfile(store.active()[0][1])


def test_name_ending_pytest_without_path_is_exit_code_judged(clone, part_dir, cand_dir,
                                                             reports_dir):
    """A command whose bare program name merely ENDS in "pytest" (notpytest) is not
    pytest: no --junitxml is appended and the exit code judges it -- here the
    program cannot even be started (rc 127), and the verdict is that exit-code
    error, not a missing junit report."""
    _cand(cand_dir, "tests/judge/api/probe.py", "PLACEHOLDER = 1\n")
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir, test_cmd="notpytest -q")
    a = res[0]
    assert not a.admitted and "error" in a.why and "junit" not in a.why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    assert store.active() == []


# ------------------------------------------------------------------ meta refusal
# a candidate that reads sibling test files, the judge dirs or the machine tests the
# harness, not the part: meta_reason says so before a number or a run is spent.
# The machine paths in test data are built by concatenation so this file itself
# never carries one past the hygiene scan's pattern (see test_public_hygiene).

def test_meta_reason_refuses_sibling_test_reference():
    clone, cand = "/run/clones/api", "/run/judge-cand/api-1"
    globber = ('import pathlib\n\n\n'
               'def test_siblings():\n'
               '    for p in pathlib.Path(__file__).parent.glob("test_api_j*.py"):\n'
               '        open(p).read()\n')
    assert judge.meta_reason(globber.encode("utf-8"), clone, cand)
    opener = ('def test_sibling():\n'
              '    open("tests/judge/a/test_a_j1.py").read()\n')
    assert judge.meta_reason(opener.encode("utf-8"), clone, cand)
    cand_ref = ('def test_own():\n'
                '    open("judge-cand/api-1/test_a.py").read()\n')
    assert judge.meta_reason(cand_ref.encode("utf-8"), clone, cand)


def test_meta_regex_new_and_old_judge_names():
    """_META_TEST_RE refuses a judge test that names other judge tests in BOTH
    spellings of the name -- the part-carried one the gate uses now and the bare one
    an older run's store still holds -- in their plain and glob forms alike, and it
    keeps its hands off the ordinary test names that merely carry a j."""
    clone, cand = "/run/clones/api", "/run/judge-cand/api-1"

    def reason_of(name):
        return judge.meta_reason(('def test_ok():\n    p = "%s"\n' % name).encode("utf-8"),
                                 clone, cand)

    for name in ("test_graph_j1.py", "test_src_api_j12", "test_*_j*.py",
                 "test_graph_j[0-9]", "test_j1.py", "test_j*",
                 # the other glob spellings of the same two names, and the name as a
                 # path inside another part's judge directory
                 "test_?_j?.py", "test_[gr]*_j*.py",
                 "tests/judge/recipe/test_recipe_j1.py", "tests/judge/a/test_j2.py"):
        assert reason_of(name).startswith("names a judge test file"), name
    for name in ("test_obj1", "test_project_jobs", "test_major_json", "test_inj2",
                 # near misses an honest candidate may really write: a j at the head of
                 # the name, a j at its tail, a j followed by a letter
                 "test_jinja2_renderer", "test_job1", "test_data_j", "test_json"):
        assert reason_of(name) == "", name
    # an honest candidate that opens a PROJECT test file is not reading judge files
    assert judge.meta_reason(b'def test_ok():\n    open("tests/test_api.py")\n',
                             clone, cand) == ""
    # the bound on the scanned stem must stay above the longest name the gate builds:
    # a maximal legal part id (24 characters, plan.PART_ID) is still a judge name
    widest = "a" + "-" + "b" * 22
    assert plan.PART_ID.match(widest) and len(widest) == 24
    name = judge.judge_file_name(widest, 1)
    assert name == "test_a_" + "b" * 22 + "_j1.py"
    assert reason_of(name).startswith("names a judge test file"), name


def test_meta_reason_refuses_absolute_paths(clone, cand_dir):
    src = ('import pathlib\n\n\n'
           'def test_abs():\n'
           '    p = %r\n'
           '    assert pathlib.Path(p).exists()\n' % str(clone))
    assert judge.meta_reason(src.encode("utf-8"), str(clone), str(cand_dir))
    home = ('def test_home():\n'
            '    p = "%s"\n'
            '    assert p.endswith("y")\n'
            % ("/home/" + "x/y",))
    assert judge.meta_reason(home.encode("utf-8"), str(clone), str(cand_dir))
    # a comment is not a string literal: a file that parses carries no machine path
    # in its code, and stays admissible on that count
    comment = ('# the runner lives at %s on the build machine\n'
               'def test_ok():\n'
               '    assert 1 == 1\n' % ("/home/" + "x/y",))
    assert judge.meta_reason(comment.encode("utf-8"), str(clone), str(cand_dir)) == ""


def test_meta_reason_accepts_plain_test(clone, cand_dir):
    src = ('import src.api\n\n\n'
           'def test_value():\n'
           '    assert src.api.VALUE == 2\n')
    assert judge.meta_reason(src.encode("utf-8"), str(clone), str(cand_dir)) == ""


def test_meta_reason_answers_a_repeated_token_blob_at_once(clone, cand_dir):
    """The name refusal scans a BOUNDED stretch of characters, so a candidate that is
    one long run of them cannot back the gate into a scan of every start against every
    later character. Nothing times this call: admit() runs it per candidate before the
    judge run's own timeout exists, and the whole round waits on it -- so a 480 KiB blob
    of one repeated token has to be answered, not chewed through (an unbounded stem
    quantifier here took 95s on this input)."""
    blob = ("test_a" * 80000).encode("utf-8")        # 80000 starts, one long run
    started = time.monotonic()
    answer = judge.meta_reason(blob, "/run/clones/api", "/run/judge-cand/api-1")
    elapsed = time.monotonic() - started
    assert isinstance(answer, str)
    assert elapsed < 10.0, "meta_reason took %.1fs on a 480 KiB blob" % elapsed


def test_meta_reason_edge_cases(clone, cand_dir, part_dir):
    clone, cand = "/run/clones/api", "/run/judge-cand/api-1"
    assert judge.meta_reason(b"", clone, cand) == ""           # nothing to read
    assert judge.meta_reason(b"def test_x():\n    assert 1 == 2\n", "", "") == ""
    # the bracket and ? spellings of the glob, and a backslash-spelled judge dir
    assert judge.meta_reason(b'x = "test_j[0]"\n', clone, cand)
    assert judge.meta_reason(b'x = "test_j?"\n', clone, cand)
    assert judge.meta_reason(b'x = "tests\\judge\\a.py"\n', clone, cand)
    # a Windows drive path in a literal (assembled so this file itself names none)
    bs = "\\"
    lit = '"' + "C" + ":" + bs * 2 + "Users" + bs * 2 + "bob" + '"'
    assert judge.meta_reason(("def test_w():\n    p = %s\n    assert p\n"
                              % lit).encode("utf-8"), clone, cand)
    # an unparsable file is searched as text: /home/ anywhere, even in a comment
    assert judge.meta_reason(("def test_broken(:\n    # see %s\n"
                              % ("/home/" + "x/y",)).encode("utf-8"), clone, cand)
    # the run root (the parent of the clone's parent) counts as much as the clone
    assert judge.meta_reason(b'p = "/run/somewhere"\n', clone, cand)
    # a path given with backslashes still matches, after forward-slash form
    wclone = "C:" + bs + "run" + bs + "clones" + bs + "api"
    assert judge.meta_reason(("p = r'%s'\n" % wclone).encode("utf-8"), wclone, cand)
    # the slash-folded form of a backslash-given clone: the text holds forward
    # slashes, the parameter backslashes, and no drive pattern may be what fires
    folded = "run" + bs + "clones" + bs + "api"
    assert judge.meta_reason(b"p = 'run/clones/api'\n", folded, cand)
    # an f-string: ast descends into its literal parts, /home/ is still a literal
    assert judge.meta_reason(b'x = f"/home/{p}"\n', clone, cand)
    # a NUL byte makes ast refuse the file (ValueError): the text fallback runs
    assert judge.meta_reason(b'x = "\x00/home/' + b'x"\n', clone, cand)
    assert judge.meta_reason(b'x = "\x00"\n', clone, cand) == ""
    # pathological nesting must not raise out of the gate: any answer (refusal or
    # acceptance) is fine, a crash would stop the whole part instead of one candidate
    deep = b"x = " + b"(" * 100000 + b"1" + b")" * 100000
    assert isinstance(judge.meta_reason(deep, clone, cand), str)
    # and a big ordinary file is still simply accepted (no exception, no refusal)
    big = ("import src.api\n\n\n" + "# padding line\n" * 50000
           + 'def test_value():\n    assert src.api.VALUE == 2\n')
    assert judge.meta_reason(big.encode("utf-8"), clone, cand) == ""
    # a refused hash is known across a store reload, like a dropped test's
    store = judge.JudgeStore(str(part_dir), "api")
    store.refuse("deadbeef")
    assert judge.JudgeStore(str(part_dir), "api").known("deadbeef")


def test_admit_refuses_meta_candidate_without_spending_a_number(
        clone, part_dir, cand_dir, reports_dir, monkeypatch):
    _cand(cand_dir, "tests/judge/api/test_a_meta.py",
          'import pathlib\n\n\n'
          'def test_siblings():\n'
          '    for p in pathlib.Path(__file__).parent.glob("test_api_j*.py"):\n'
          '        open(p).read()\n')
    _cand(cand_dir, "tests/judge/api/test_b_plain.py", FAILING)
    runs = []
    real_run = testrun._run

    def counting_run(argv, cwd, timeout, label="test"):
        runs.append(argv)
        return real_run(argv, cwd, timeout, label)

    monkeypatch.setattr(testrun, "_run", counting_run)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir)
    by_file = {a.file: a for a in res}
    meta = by_file["tests/judge/api/test_a_meta.py"]
    assert not meta.admitted and meta.check_id == ""
    assert meta.why.startswith(judge.META_REFUSED)
    plain = by_file["tests/judge/api/test_b_plain.py"]
    assert plain.admitted and plain.check_id == "api.j1"   # the meta one spent nothing
    assert (_judge_dir(clone, "api") / "test_api_j1.py").is_file()
    assert len(runs) == 1                                  # the meta candidate never ran
    # the same bytes never come back: refused again by the recorded hash, no run
    res2 = _admit(store, clone, cand_dir, reports_dir)
    meta2 = next(a for a in res2 if a.file == "tests/judge/api/test_a_meta.py")
    assert not meta2.admitted and meta2.check_id == ""
    assert len(runs) == 1                                  # still only the plain run
    # and the numbers stay uncontaminated: the next plain test is api.j2
    _cand(cand_dir, "tests/judge/api/test_c_plain.py", FAILING2)
    res3 = _admit(store, clone, cand_dir, reports_dir)
    c = next(a for a in res3 if a.file == "tests/judge/api/test_c_plain.py")
    assert c.admitted and c.check_id == "api.j2"


def test_unbuildable_command_is_an_error_not_a_crash(clone, part_dir, cand_dir,
                                                     reports_dir):
    """An empty command or an unterminated quote cannot be split into an argv: admit
    still answers one Admission per candidate (why mentions error), leaves no staged
    debris in the clone, and the staged number stays spent -- spent numbers never
    come back, so the next workable command continues the sequence."""
    _cand(cand_dir, "tests/judge/api/test_fail.py", FAILING)
    store = judge.JudgeStore(str(part_dir), "api")
    res = _admit(store, clone, cand_dir, reports_dir, test_cmd='python3 -c "print(1)')
    assert len(res) == 1 and not res[0].admitted and "error" in res[0].why
    assert not (_judge_dir(clone, "api") / "test_api_j1.py").exists()
    res2 = _admit(store, clone, cand_dir, reports_dir, test_cmd="")
    assert len(res2) == 1 and not res2[0].admitted and "error" in res2[0].why
    assert not (_judge_dir(clone, "api") / "test_api_j2.py").exists()
    assert store.active() == []
    res3 = _admit(store, clone, cand_dir, reports_dir)      # the same bytes, a good cmd
    assert res3[0].admitted and res3[0].check_id == "api.j3"
