"""The build team's round loop, offline on the swarm's fake agent: one shared clone
per part, coder turns in parallel under a seat limit with the judge seat reserved,
judge diagnoses and fail-first admitted tests, ownership restorations reaching the
next prompt, every stop (no progress, round cap, budget, soft wall time, failed
setup), disputed tests, held requests, the ready-owner reopen with its parked
requester and the file hand-over, and the state file.

The plan's checks are cmd checks that pass when the part's coder writes its
done.txt, and the judge behaviour writes a failing pytest file into the candidate
directory its prompt names (the absolute cand_rel path). Real git, real pytest in
tmp_path; the agent is tests/fake_swarm_agent.py."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time

import pytest

from lib.team import agents, gitops, judge, loop, plan, prompts
from swarm_fixtures import FAKE, git_repo
from team_fixtures import fake_env, odd_names_supported, tiny_repo

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# --team is refused on Windows unless --goal is given (lib/team/cli.py), and this
# module is the build itself: every test that calls run.build() spawns agent
# children over POSIX-shaped clones and cannot pass there. The two pure tests
# never build and keep running.
nt_skip = pytest.mark.skipif(os.name == "nt",
                             reason="--team builds on Linux and macOS only")

PY = sys.executable.replace("\\", "/")
TEST_CMD = "%s -m pytest -q" % PY
DONE_CHECK = ('- [ ] {pid} done -- check: cmd python3 -c "import pathlib,sys; '
              'sys.exit(0 if pathlib.Path(\'src/{pid}/done.txt\').exists() else 1)"')


def plan_text(parts=("api", "ui"), setup=""):
    lines = ["# Goal", "Make both halves true.", "",
             "# Test command", TEST_CMD, ""]
    if setup:
        lines += ["# Setup", setup, ""]
    lines += ["# Checklist", "- [ ] the suite is green -- check: cmd %s" % TEST_CMD, ""]
    for pid in parts:
        lines += ["# Part: %s" % pid, "Owns: src/%s/" % pid, "",
                  "Make %s true." % pid, "", "## Checks", DONE_CHECK.format(pid=pid), ""]
    return "\n".join(lines)


# --------------------------------------------------------------------- behaviours
_HEAD = '''
import contextlib, os, pathlib, re, time

def _calls(d, name):
    f = d / name
    n = int(f.read_text()) if f.exists() else 0
    f.write_text(str(n + 1))
    return n + 1

def _wait(d, name, seconds=8.0):
    end = time.time() + seconds
    while not (d / name).exists() and time.time() < end:
        time.sleep(0.02)
    return (d / name).exists()

def _conc(d, pid):
    others = [p.name for p in d.iterdir() if p.name.startswith("coder-live-")]
    with open(d / "coder_conc", "a", encoding="utf-8") as fh:
        fh.write(str(len(others)) + "\\n")
    (d / ("coder-live-" + pid)).write_text("x")

def _release(d, pid):
    with contextlib.suppress(OSError):
        (d / ("coder-live-" + pid)).unlink()

def _jconc(d):
    others = [p.name for p in d.iterdir() if p.name.startswith("judge-live-")]
    with open(d / "judge_conc", "a", encoding="utf-8") as fh:
        fh.write(str(len(others)) + "\\n")
    me = d / ("judge-live-" + str(os.getpid()))
    me.write_text("x")
    return me

def _done(cwd, pid):
    with open(os.path.join(cwd, "src", pid, "done.txt"), "w") as fh:
        fh.write("done\\n")
'''

_CODER_WRITE_AT = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    need = {"api": {{API_N}}, "ui": {{UI_N}}}.get(pid, 1)
    if call >= need:
        _done(cwd, pid)
    return 0, "wrote " + pid + " round " + str(call)
'''

_CODER_IDLE = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    return 0, "thought about " + pid + " round " + str(call)
'''

_CODER_CHANGES = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api":
        with open(os.path.join(cwd, "src", "api", "log.txt"), "a") as fh:
            fh.write("attempt " + str(call) + "\\n")
    else:
        _done(cwd, pid)
    return 0, "changed " + pid + " round " + str(call)
'''

_CODER_CHANGES_BOTH = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    return 0, "changed " + pid + " round " + str(call)
'''

_JUDGE_DIAG = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    return 0, "DIAGNOSIS: the done file never lands\\nCANDIDATES: none"
'''

_JUDGE_DIAG_THINK = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    return 0, ("DIAGNOSIS: <thinking>a thought no report may carry</thinking> the done "
               "file never lands\\nsecond line of the reply\\nCANDIDATES: none")
'''

_JUDGE_CAND = _HEAD + '''
CANDIDATE = ("import pathlib\\n\\n\\ndef test_j():\\n"
             "    assert pathlib.Path('src/api/done.txt').exists()\\n")

def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    me = _jconc(d)                     # how many other judges were live when this began
    text = "DIAGNOSIS: still broken\\nCANDIDATES: none"
    m_part = re.search(r"part '(\\w+)'", prompt)
    m_cand = re.search(r"ONLY under (\\S+) --", prompt)
    if (m_part and m_part.group(1) == "api" and m_cand
            and not (d / "judge_written").exists()):
        (d / "judge_written").write_text("x")
        p = pathlib.Path(m_cand.group(1)) / "test_never.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(CANDIDATE)
        text = "DIAGNOSIS: done.txt never lands\\nCANDIDATES: test_never.py"
    with contextlib.suppress(OSError):
        me.unlink()
    return 0, text
'''


def _coder_write_at(api_n=1, ui_n=1):
    return (_CODER_WRITE_AT.replace("{{API_N}}", str(api_n))
            .replace("{{UI_N}}", str(ui_n)))


_CODER_CHANGES_DONE = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    need = {"api": {{API_N}}, "ui": {{UI_N}}}.get(pid, 1)
    if call >= need:
        _done(cwd, pid)
    return 0, "changed and wrote " + pid + " round " + str(call)
'''


def _coder_changes_done(api_n=1, ui_n=1):
    return (_CODER_CHANGES_DONE.replace("{{API_N}}", str(api_n))
            .replace("{{UI_N}}", str(ui_n)))


# ----------------------------------------------------------------------- harness
class _Clock:
    """A fake monotonic clock that advances a big step per call: the run reads it
    once at start and once per round-window end, so a past-wall-time window decides."""

    def __init__(self, start=0.0, step=100.0):
        self.t = start
        self.step = step

    def __call__(self):
        value = self.t
        self.t += self.step
        return value


def _make(tmp_path, monkeypatch, *, roles=None, knobs=None, plan_txt=None,
          events=None, clock=None, sleep=None, tag="run"):
    root = tmp_path / ("team-" + tag)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".no-hooks").mkdir(exist_ok=True)
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / ("wts-" + tag)))
    repo = tiny_repo(tmp_path / ("repo-" + tag))
    fake = fake_env(tmp_path / tag, roles or {})
    for name, value in fake.items():
        monkeypatch.setenv(name, value)
    if sleep is not None:
        monkeypatch.setenv("FAKE_SWARM_SLEEP", str(sleep))
    p = plan.parse_plan(plan_txt or plan_text())
    git = gitops.Git(str(root / ".no-hooks"))
    launcher = agents.Launcher([sys.executable, str(FAKE)], str(root), str(repo), 30, 30)
    sessions = agents.Sessions(True, 128000, context_of=lambda cwd, sid: None)
    kwargs = {}
    if events is not None:
        kwargs["events"] = events
    if clock is not None:
        kwargs["clock"] = clock
    run = loop.Run(p, str(root), str(repo), knobs or loop.Knobs(), launcher, git,
                   sessions=sessions, **kwargs)
    return run, root, pathlib.Path(repo), pathlib.Path(fake["FAKE_SWARM_DIR"])


def _call_lines(fake_dir):
    f = fake_dir / "calls.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


def _role_of(argv):
    return pathlib.Path(argv[argv.index("--role-file") + 1]).stem


def _turn_json(root, pid, n):
    return json.loads((root / "parts" / pid / ("turn-%d.json" % n)).read_text())


def _clone(root, pid):
    return root / "clones" / pid


_RULE = re.compile(r"^(Edit|Read)\((.+)\)$")


def _deny_rules(root):
    """Every deny rule the launcher wrote at <root>/agents/team.settings.json, as
    (tool, path, is_dir): `Edit(//a/b/**)` -> ("Edit", "/a/b", True) and `Read(//a/b)`
    -> ("Read", "/a/b", False). The trailing /** is the rule grammar's "this directory
    and below"; the // is its spelling of an absolute path."""
    path = pathlib.Path(str(root)) / "agents" / "team.settings.json"
    deny = json.loads(path.read_text(encoding="utf-8"))["permissions"]["deny"]
    out = []
    for rule in deny:
        m = _RULE.match(rule)
        assert m, "not an Edit/Read path rule: %r" % rule
        text, is_dir = m.group(2), m.group(2).endswith("/**")
        if is_dir:
            text = text[:-3]
        out.append((m.group(1), os.path.realpath("/" + text.lstrip("/")), is_dir))
    return out


def _covers(rule_path, is_dir, cand):
    """Does one deny rule cover `cand` -- the directory itself, or, for a /** rule,
    anything below it?"""
    cand = os.path.realpath(str(cand))
    return cand == rule_path or (is_dir and cand.startswith(rule_path + os.sep))


# ------------------------------------------------------------------- scheduling
@nt_skip
def test_two_parts_ready_in_parallel(tmp_path, monkeypatch):
    events = []
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_write_at()},
        events=lambda kind, **fields: events.append((kind, fields)), sleep=0.5)
    assert run.build() == "ready"
    assert run.parts["api"].ready and run.parts["ui"].ready
    coder_counts = [int(line.split()[1])
                    for line in (fake / "counts").read_text().splitlines()
                    if line.startswith("team-coder ")]
    assert any(count >= 2 for count in coder_counts)      # the two turns overlapped
    assert {"clone", "turn", "checks", "ready"} <= {kind for kind, _ in events}


@nt_skip
def test_judge_seat_reserved(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _conc(d, pid)
    call = _calls(d, "coder-calls-" + pid)
    if pid == "ui":
        # hold the live marker until the judge has acknowledged seeing it
        assert _wait(d, "judge_started", 10.0), "the judge never started"
        assert _wait(d, "judge_ack", 10.0), "the judge never saw the coder"
        _done(cwd, pid)
    if pid == "api" and call >= 2:
        _done(cwd, pid)
    _release(d, pid)
    return 0, "progress " + pid
'''
    judge_src = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    seen = _wait(d, "coder-live-ui", 10.0)
    (d / "judge_saw_ui").write_text("yes" if seen else "no")
    (d / "judge_ack").write_text("x")
    return 0, "DIAGNOSIS: api is late\\nCANDIDATES: none"
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder, "team-judge": judge_src},
        knobs=loop.Knobs(seats=2))
    assert run.build() == "ready"
    # every coder logged zero other coder turns live when its own began (one seat)
    assert [int(x) for x in (fake / "coder_conc").read_text().split()] == [0, 0, 0]
    assert (fake / "judge_saw_ui").read_text() == "yes"    # judge ran while ui was live
    assert any(jr["part"] == "api" for jr in run.judge_runs)


@nt_skip
def test_coder_session_resumed_judge_session_separate(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": _JUDGE_DIAG})
    assert run.build() == "ready"
    calls = _call_lines(fake)
    coder_sid = _turn_json(root, "api", 1)["session"]
    assert coder_sid.startswith("sess-")
    second = [a for a in calls
              if _role_of(a) == "team-coder"
              and a[a.index("-f") + 1] == str(root / "parts" / "api" / "turn-2.prompt.md")]
    assert second and second[0][-2:] == ["--resume", coder_sid]
    coder_sids = set()
    for pid in ("api", "ui"):
        for n in (1, 2):
            path = root / "parts" / pid / ("turn-%d.json" % n)
            if path.exists():
                coder_sids.add(json.loads(path.read_text())["session"])
    for a in calls:
        if _role_of(a) == "team-judge":
            assert not coder_sids & set(a)                 # no judge resumed a coder


@nt_skip
def test_turn_json_has_session_and_tokens_from_pretty_fake(tmp_path, monkeypatch):
    # the fake now prints the record the real agent prints -- one pretty-printed
    # object (indent 2) -- so the turn record must still carry its session and usage
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_write_at()})
    assert run.build() == "ready"
    data = _turn_json(root, "api", 1)
    assert data["session"] != "" and data["session"].startswith("sess-")
    assert data["tokens_in"] > 0 and data["tokens_out"] > 0


# ---------------------------------------------------------------- judge and checks
@nt_skip
def test_judge_diagnosis_reaches_next_prompt(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": _JUDGE_DIAG})
    assert run.build() == "ready"
    assert "DIAGNOSIS: the done file never lands" in run.parts["api"].diagnoses[0]
    text = (root / "parts" / "api" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "DIAGNOSIS: the done file never lands" in text


@nt_skip
def test_judge_cand_dir_not_denied(tmp_path, monkeypatch):
    # a deny rule beats a grant, so a candidate dir under parts/** could never be
    # written: the judge's candidates must sit outside EVERY rule of the deny block
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": _JUDGE_DIAG})
    assert run.build() == "ready"
    judge_calls = [a for a in _call_lines(fake) if _role_of(a) == "team-judge"]
    assert judge_calls
    rules = _deny_rules(root)
    assert rules                                       # a block to read, not none
    for argv in judge_calls:
        cand = argv[argv.index("-D") + 1]              # the dir the judge was given
        for tool, path, is_dir in rules:
            assert not _covers(path, is_dir, cand), "%s(%s) denies %s" % (
                tool, path, cand)
        # the candidate tests still land under tests/judge/<pid>/ inside it
        assert os.path.isdir(os.path.join(cand, "tests", "judge", "api"))
    # nothing was fixed by loosening the block: parts/, agents/ and asks/ stay sealed
    # to both tools, and the judge's own files (prompt, reply, store) live under parts/
    sealed = {path for _tool, path, _is_dir in rules}
    for name in ("parts", "agents", "asks"):
        sealed_here = os.path.realpath(os.path.join(str(root), name))
        assert sealed_here in sealed
        assert [(t, d) for t, p, d in rules if p == sealed_here] == [("Edit", True),
                                                                     ("Read", True)]
    assert (root / "parts" / "api" / "judge" / "1" / "prompt.md").is_file()
    assert not (root / "parts" / "api" / "judge" / "1" / "cand").exists()


@nt_skip
def test_judge_reply_saved(tmp_path, monkeypatch):
    # the judge's whole reply goes to parts/<pid>/judge/<n>/reply.md, thinking scrubbed
    # out -- the report keeps only a pointer to it (see test_team_finish)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1),
               "team-judge": _JUDGE_DIAG_THINK})
    assert run.build() == "ready"
    assert [jr["n"] for jr in run.judge_runs if jr["part"] == "api"] == [1]
    reply = root / "parts" / "api" / "judge" / "1" / "reply.md"
    assert reply.is_file()
    text = reply.read_text(encoding="utf-8")
    # the FULL reply: the CANDIDATES line parse_diagnosis cuts, and every line of it
    assert "the done file never lands" in text
    assert "second line of the reply" in text and "CANDIDATES: none" in text
    # no thinking span survives the write
    assert "<thinking>" not in text and "a thought no report" not in text


@nt_skip
def test_judge_reply_with_a_lone_surrogate(tmp_path, monkeypatch):
    # a reply that cannot encode as UTF-8: --json escapes a lone surrogate in the
    # record, so the result text can carry \udcff (the same bytes that make git name a
    # file oddly). Writing reply.md must not raise -- losing the part to a reply file
    # would be the worse outcome -- so those bytes go in as the replacement character.
    judge_src = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    return 0, "DIAGNOSIS: bad \\udcff name\\nCANDIDATES: none"
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": judge_src})
    assert run.build() == "ready"                        # no "error api" stop
    assert run.parts["api"].stopped == ""
    assert run.parts["api"].ready
    reply = root / "parts" / "api" / "judge" / "1" / "reply.md"
    assert reply.is_file()
    text = reply.read_text(encoding="utf-8")             # reads back as strict UTF-8
    text.encode("utf-8")                                 # nothing unencodable survives
    assert "DIAGNOSIS: bad" in text and "CANDIDATES: none" in text
    assert "name" in text and "�" in text           # the bytes it could not be


@nt_skip
def test_judge_interrupted_mid_call_still_saves_its_reply(tmp_path, monkeypatch):
    # Ctrl-C while the judge is mid-call: the child is ended by the stop, its record
    # never comes, and the turn still leaves a reply file -- the report's pointer must
    # never name a path that is not there
    judge_src = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    time.sleep(30.0)                                       # ended only by the stop
    return 0, "never reached"
'''
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _calls(d, "coder-calls-" + pid)
    if pid == "ui":
        _done(cwd, pid)
    return 0, "thinking about " + pid
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder, "team-judge": judge_src})
    seen = {}
    th = threading.Thread(target=lambda: seen.setdefault("r", run.build()))
    th.start()
    deadline = time.time() + 20
    while time.time() < deadline and not (fake / "judge_started").exists():
        time.sleep(0.05)
    assert (fake / "judge_started").exists(), "the judge never started"
    run.interrupt()                                        # from another thread
    th.join(timeout=60)
    assert not th.is_alive(), "build() hung after the interrupt"
    assert seen["r"] == "interrupted"
    reply = root / "parts" / "api" / "judge" / "1" / "reply.md"
    assert reply.is_file() and reply.read_text(encoding="utf-8") == "\n"
    assert not [jr for jr in run.judge_runs
                if jr["part"] == "api" and jr["diagnosis"]]


def test_judge_cand_dir_names_cannot_collide(tmp_path, monkeypatch):
    # <pid>-<n> is ONE path component under judge-cand/, which is safe because the plan's
    # id grammar keeps every separator and dot out of a part id; and no two turns of any
    # pair of (id, number) below land in the same directory
    run, root, repo, fake = _make(tmp_path, monkeypatch)    # pure: never built
    base = os.path.join(str(root), "judge-cand")
    assert run._cand_dir("api", 1) == os.path.join(base, "api-1")
    for bad in ("../escape", "a/b", "/abs", "", ".", "..", "-x", "UPPER",
                "a" * 25, "a b", "a\tb", "a\nb"):
        assert not plan.PART_ID.match(bad), bad             # never reaches _cand_dir
    assert len({run._cand_dir(p, k) for p, k in
                (("a", 1), ("a-1", 1), ("a", 11), ("a-1", 11), ("a-11", 1),
                 ("api", 2), ("a-1", 2))}) == 7


@nt_skip
def test_judge_cand_dir_is_per_turn(tmp_path, monkeypatch):
    # <pid>-<n>: one candidate dir per judge turn, so the judge of turn 2 never finds
    # its own last attempt waiting for it (and a stale file is never re-admitted)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_changes_done(api_n=3, ui_n=1),
               "team-judge": _JUDGE_CAND})
    assert run.build() == "ready"
    ns = sorted(jr["n"] for jr in run.judge_runs if jr["part"] == "api")
    assert len(ns) >= 2, ns
    first = root / "judge-cand" / ("api-%d" % ns[0]) / "tests" / "judge" / "api"
    assert [p.name for p in first.iterdir()] == ["test_never.py"]
    for n in ns[1:]:
        later = root / "judge-cand" / ("api-%d" % n) / "tests" / "judge" / "api"
        assert later.is_dir() and list(later.iterdir()) == []


@nt_skip
def test_judge_cand_dir_outside_deny_with_a_space(tmp_path, monkeypatch):
    # the run root names a space: the deny rules, the judge's grant and the -D path all
    # carry it, and the candidate dir still falls outside every rule
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": _JUDGE_DIAG},
        tag="a run")
    assert run.build() == "ready"
    argvs = [a for a in _call_lines(fake) if _role_of(a) == "team-judge"]
    assert argvs
    rules = _deny_rules(root)
    for argv in argvs:
        cand = argv[argv.index("-D") + 1]
        assert " " in cand
        for tool, path, is_dir in rules:
            assert not _covers(path, is_dir, cand), "%s(%s) denies %s" % (
                tool, path, cand)
    assert (root / "parts" / "api" / "judge" / "1" / "reply.md").is_file()


@nt_skip
def test_judge_timeout_saves_an_empty_reply(tmp_path, monkeypatch):
    # a judge the child never answered: the reply file is still there (empty), so the
    # report's pointer never names a missing file, and no diagnosis is invented
    judge_src = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    return 5, "ignored"                                # no record: stdout stays empty
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": judge_src})
    assert run.build() == "ready"
    reply = root / "parts" / "api" / "judge" / "1" / "reply.md"
    assert reply.is_file() and reply.read_text(encoding="utf-8").strip() == ""
    assert not [jr for jr in run.judge_runs
                if jr["part"] == "api" and jr["diagnosis"]]


@nt_skip
def test_admitted_judge_test_binds_next_round(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_changes_done(api_n=3, ui_n=1),
               "team-judge": _JUDGE_CAND})
    assert run.build() == "ready"
    api = run.parts["api"]
    admitted = [a for jr in run.judge_runs if jr["part"] == "api" for a in jr["admissions"]]
    assert any(a.admitted and a.check_id == "api.j1" for a in admitted)
    assert api.admitted_round["api.j1"] == 1               # admitted after round 1
    assert api.strikes["api.j1"] == 1                      # it bound the round-2 checks
    assert api.round == 3                                  # only the coder's fix freed it
    assert (_clone(root, "api") / "tests" / "judge" / "api" / "test_api_j1.py").exists()


@nt_skip
def test_disputed_test_dropped(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_changes_done(api_n=4, ui_n=1),
               "team-judge": _JUDGE_CAND})
    assert run.build() == "ready"
    api = run.parts["api"]
    assert api.disputed == {"api.j1": 3}                   # two failing rounds post-admission
    assert any(d["part"] == "api" and d["check_id"] == "api.j1" and d["round"] == 3
               for d in run.dropped)
    judge_dir = _clone(root, "api") / "tests" / "judge" / "api"
    assert not list(judge_dir.glob("test_*.py"))           # gone from the clone
    store = judge.JudgeStore(str(root / "parts" / "api"), "api")
    assert store.active() == []
    # the one judge seat: never a second judge live beside a running one
    assert [int(x) for x in (fake / "judge_conc").read_text().split()] == [0, 0, 0]


@nt_skip
def test_judge_prompt_names_earlier_tests_and_their_fate(tmp_path, monkeypatch):
    # run_judge fills the prompt's "Your earlier tests:" from the part's JudgeStore:
    # an admitted test reads active, and once it went as disputed its line carries
    # no reason (the store keeps the ids, not the why)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_changes_done(api_n=4, ui_n=1),
               "team-judge": _JUDGE_CAND})
    assert run.build() == "ready"
    assert run.parts["api"].disputed == {"api.j1": 3}
    texts = [p.read_text(encoding="utf-8")
             for p in sorted((root / "parts" / "api" / "judge").glob("*/prompt.md"))]
    assert "Your earlier tests:" in texts[-1]
    assert any("- api.j1: active" in t for t in texts)
    assert any("- api.j1: dropped as disputed" in t for t in texts)
    assert not any("- api.j1: dropped as disputed --" in t for t in texts)
    assert "Never read, parse, import, glob or inspect other test files" in texts[-1]


@nt_skip
def test_ownership_finding_reaches_next_prompt(tmp_path, monkeypatch):
    # the odd name the fake coder plants below (b"\xff.py") needs a filesystem that
    # takes non-UTF-8 names: APFS refuses it with EILSEQ, Windows outright
    if not odd_names_supported(tmp_path, b"\xff.py"):
        pytest.skip("the filesystem refuses the non-UTF-8 name b'\\xff.py' "
                    "(macOS APFS gives EILSEQ; Windows, an illegal-character error)")
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 1:
        with open(os.path.join(cwd, "src", "ui", "b.py"), "w") as fh:
            fh.write("X = 2\\n")
        # and a file whose name is not even valid UTF-8, also not api's to write
        with open(os.path.join(cwd, "src", "ui", os.fsdecode(b"\\xff.py")), "w") as fh:
            fh.write("nope\\n")
    else:
        _done(cwd, pid)
    return 0, "edited " + pid
'''
    run, root, repo, fake = _make(tmp_path, monkeypatch, roles={"team-coder": coder})
    assert run.build() == "ready"
    assert (_clone(root, "api") / "src" / "ui" / "b.py").read_text() == "X = 1\n"  # reverted
    assert sorted(p.name for p in (_clone(root, "api") / "src" / "ui").iterdir()) \
        == ["b.py"]                                        # the odd name is gone too
    assert _turn_json(root, "api", 1)["findings"] == [
        ["out_of_scope", "src/ui/b.py"], ["out_of_scope", "src/ui/\udcff.py"]]
    assert "src/ui/b.py" in (root / "parts" / "api" / "turn-2.prompt.md").read_text()


@nt_skip
def test_judge_candidate_cap(tmp_path, monkeypatch):
    judge_src = _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    (d / "judge_started").write_text("x")
    if (d / "judge_written").exists():
        return 0, "DIAGNOSIS: again\\nCANDIDATES: none"
    (d / "judge_written").write_text("x")
    m = re.search(r"ONLY under (\\S+) --", prompt)
    base = pathlib.Path(m.group(1))
    base.mkdir(parents=True, exist_ok=True)
    for i in (1, 2, 3, 4, 5):
        (base / ("test_a%d.py" % i)).write_text(
            "import pathlib\\n\\n\\ndef test_j():\\n"
            "    assert pathlib.Path('src/api/done.txt').exists(), %d\\n" % i)
    return 0, "DIAGNOSIS: five candidates\\nCANDIDATES: many"
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_write_at(api_n=2, ui_n=1), "team-judge": judge_src},
        knobs=loop.Knobs(judge_candidates=3))
    assert run.build() == "ready"
    adm = [a for jr in run.judge_runs if jr["part"] == "api" for a in jr["admissions"]]
    assert sorted(a.check_id for a in adm if a.admitted) == ["api.j1", "api.j2", "api.j3"]
    assert not [a for a in adm if not a.admitted]          # the extras never reached the gate
    left = sorted(p.name for p in (root / "judge-cand" / "api-1"
                                   / "tests" / "judge" / "api").iterdir())
    assert left == ["test_a1.py", "test_a2.py", "test_a3.py"]   # first 3 by filename kept
    clone_dir = _clone(root, "api") / "tests" / "judge" / "api"
    assert sorted(p.name for p in clone_dir.iterdir() if p.name.startswith("test_")) \
        == ["test_api_j1.py", "test_api_j2.py", "test_api_j3.py"]


# --------------------------------------------------------------------------- stops
@nt_skip
def test_no_progress_stop(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 2:
        (d / "api2_started").write_text("x")
    if pid == "ui":
        _wait(d, "stopped", 30.0)                          # ui's turn outlives the stop itself
    return 0, "thinking about " + pid
'''

    def events(kind, **fields):                            # the stop, as a file the fake can see
        if kind == "stop":
            (pathlib.Path(os.environ["FAKE_SWARM_DIR"]) / "stopped").write_text("x")

    run, root, repo, fake = _make(tmp_path, monkeypatch, roles={"team-coder": coder},
                                  events=events)
    assert run.build() == "no progress api"
    assert (fake / "stopped").exists()
    assert run.parts["api"].round == 2
    assert _turn_json(root, "ui", 1)["round"] == 1         # ui's in-flight turn finished
    assert len(_call_lines(fake)) == 4                     # 2 api coders, 1 api judge, 1 ui coder
    assert (fake / "coder-calls-ui").read_text() == "1"    # nothing started after the stop
    assert not (root / "parts" / "ui" / "judge").exists()


@nt_skip
def test_round_cap_stop(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _CODER_CHANGES},
        knobs=loop.Knobs(max_rounds=2))
    assert run.build() == "round cap api"
    assert run.parts["api"].round == 2
    assert run.parts["ui"].ready


@nt_skip
def test_budget_stop_before_dispatch(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _CODER_IDLE},
        plan_txt=plan_text(parts=("api",)),
        knobs=loop.Knobs(budget_tokens=150))
    assert run.build() == "budget"
    assert len(_call_lines(fake)) <= 2                     # two 110-token calls, then off
    assert run.tokens == 220


@nt_skip
def test_wall_time_soft(tmp_path, monkeypatch):
    # a window whose parts all became ready is healthy: the past wall time is soft
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_write_at()},
        knobs=loop.Knobs(wall_time=1), clock=_Clock(), tag="a")
    assert run.build() == "ready"
    # a window with nothing ready and nothing shrunk is unhealthy: the run stops
    run2, root2, repo2, fake2 = _make(
        tmp_path, monkeypatch, roles={"team-coder": _CODER_CHANGES_BOTH},
        knobs=loop.Knobs(wall_time=1), clock=_Clock(500.0), tag="b")
    assert run2.build() == "wall time"


@nt_skip
def test_timeout_turn_counts_and_continues(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 1:
        return 5, "ignored"                                # no record: stdout stays empty
    if pid == "ui" or call >= 2:
        _done(cwd, pid)
    return 0, "late work on " + pid
'''
    run, root, repo, fake = _make(tmp_path, monkeypatch, roles={"team-coder": coder})
    assert run.build() == "ready"
    assert run.parts["api"].round == 2                     # the timed-out round counted
    assert _turn_json(root, "api", 1)["timed_out"] is True
    text = (root / "parts" / "api" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert text.startswith(prompts.continue_prompt("timed out"))


@nt_skip
def test_setup_failure_stops_before_agents(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        plan_txt=plan_text(setup='python3 -c "import sys; sys.exit(3)"'))
    assert run.build() == "setup failed api"
    f = fake / "calls.jsonl"
    assert not f.exists() or not f.read_text().strip()
    # a setup that never finishes is the same stop (a timeout reads rc None)
    run2, root2, repo2, fake2 = _make(
        tmp_path, monkeypatch,
        plan_txt=plan_text(setup='python3 -c "import time; time.sleep(30)"'),
        knobs=loop.Knobs(check_timeout=1), tag="t")
    assert run2.build() == "setup failed api"
    f2 = fake2 / "calls.jsonl"
    assert not f2.exists() or not f2.read_text().strip()


# ------------------------------------------------------------------ requests & co
@nt_skip
def test_request_held_and_quoted(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 1:
        return 0, "built the api\\nREQUEST: src/ui/b.py | add x | need it"
    _done(cwd, pid)
    return 0, "done " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder}, knobs=loop.Knobs(seats=2))
    assert run.build() == "ready"
    ui_prompt = (root / "parts" / "ui" / "turn-1.prompt.md").read_text(encoding="utf-8")
    assert prompts.QUOTE_HEAD in ui_prompt and "add x" in ui_prompt
    assert run.requests_log[0]["disposition"] == "delivered to an open owner"
    assert run.requests_log[0]["from_part"] == "api" and run.requests_log[0]["to_part"] == "ui"
    assert run.parts["ui"].requests == []                  # cleared once the prompt carried them


@nt_skip
def test_state_json_written(tmp_path, monkeypatch):
    events = []
    # the run root holds a space: every derived path (clones, parts, tmp, state) does
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_write_at()},
        events=lambda kind, **fields: events.append(kind), tag="a run")
    assert run.build() == "ready"
    data = json.loads((root / "state.json").read_text())
    assert data["stop"] == ""
    assert data["parts"]["api"]["ready"] is True and data["parts"]["ui"]["ready"] is True
    assert data["parts"]["api"]["failing"] == [] and data["parts"]["api"]["commit"] == ""
    assert data["tokens"] >= 0 and isinstance(data["cache_read"], int)


@nt_skip
def test_resume_failure_retries_once_fresh(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 2:
        return 2, "no such session"                       # the resume dies
    if pid == "ui" or call >= 3:
        _done(cwd, pid)
    return 0, "round " + str(call) + " on " + pid
'''
    run, root, repo, fake = _make(tmp_path, monkeypatch, roles={"team-coder": coder})
    assert run.build() == "ready"
    t2 = _turn_json(root, "api", 2)
    assert t2["rc"] == 0                                   # only the retried turn counts
    assert t2["tokens_in"] == 100 and t2["tokens_out"] == 10
    assert t2["round"] == 2
    api_fresh = [f for f in run.fresh_starts if f["part"] == "api"]
    assert {"part": "api", "role": "coder", "round": 2, "reason": "resume failed"} in api_fresh
    # the failed attempt and the retry both hit the agent, but share one turn number
    assert (fake / "coder-calls-api").read_text() == "3"   # r1, failed r2, retried r2
    api2 = [a for a in _call_lines(fake)
            if _role_of(a) == "team-coder"
            and a[a.index("-f") + 1].endswith(os.path.join("api", "turn-2.prompt.md"))]
    assert len(api2) == 2
    assert api2[0][-2:] == ["--resume", _turn_json(root, "api", 1)["session"]]  # it was a resume
    assert "--resume" not in api2[-1]                       # retried as a fresh start


@nt_skip
def test_no_progress_ignores_new_judge_ids(tmp_path, monkeypatch):
    # the coder changes nothing; one failing judge test is admitted after round 1.
    # Its arrival must not read as progress: the part stops after round 2, not 3.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid != "api":
        # ui keeps moving the tree so only api can be the first no-progress stop
        with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
            fh.write("attempt " + str(call) + "\\n")
    return 0, "thought about " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder, "team-judge": _JUDGE_CAND})
    assert run.build() == "no progress api"
    assert run.parts["api"].round == 2                     # stopped at 2, not 3
    assert run.parts["api"].admitted_round.get("api.j1") == 1
    assert run.parts["api"].stopped == "no progress api"


def test_healthy_rule(tmp_path, monkeypatch):
    run, root, repo, fake = _make(tmp_path, monkeypatch)    # pure: never built
    assert run.healthy({"api": {"api.1", "api.2"}}, {"api": {"api.1"}}, set()) is True
    assert run.healthy({"api": {"api.1"}}, {"api": {"api.1"}}, set()) is False
    # a judge id that only appeared during the window does not count as progress
    assert run.healthy({"api": {"api.1"}}, {"api": {"api.1", "api.j1"}}, set()) is False
    assert run.healthy({"api": {"api.1"}}, {"api": {"api.1"}}, {"api"}) is True


@nt_skip
def test_interrupt_stops_the_run(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _calls(d, "coder-calls-" + pid)
    time.sleep(30.0)                                       # ended only by the stop
    return 0, "never reached " + pid
'''
    run, root, repo, fake = _make(tmp_path, monkeypatch, roles={"team-coder": coder})
    seen = {}

    def go():
        seen["result"] = run.build()

    th = threading.Thread(target=go)
    th.start()
    deadline = time.time() + 15
    while time.time() < deadline and not (fake / "calls.jsonl").exists():
        time.sleep(0.05)
    run.interrupt()                                        # from another thread
    th.join(timeout=30)
    assert not th.is_alive(), "build() hung after the interrupt"
    assert seen["result"] == "interrupted"
    assert run.stop_reason == "interrupted"


# ------------------------------------------------------- reopen, parking, hand-over
# Two parts over one shared file: a owns src/a.py (base "A = 1"), b owns src/b.py.
# Each part's cmd check greps a needle out of src/a.py -- b's needle is one only a's
# coder can write, so b can pass only after a hand-over copies a's file over.
def _needle_check(pid, needle, path):
    return ("- [ ] %s sees %s -- check: cmd python3 -c \"import pathlib,sys; "
            "sys.exit(0 if '%s' in pathlib.Path('%s').read_text() else 1)\""
            % (pid, needle, needle, path))


def _ab_plan_text(a_needle, b_needle, b_path="src/a.py"):
    return "\n".join([
        "# Goal", "Hand the constants over.", "",
        "# Test command", TEST_CMD, "",
        "# Checklist", "- [ ] the suite is green -- check: cmd %s" % TEST_CMD, "",
        "# Part: a", "Owns: src/a.py", "", "Keep the a file true.", "",
        "## Checks", _needle_check("a", a_needle, "src/a.py"), "",
        "# Part: b", "Owns: src/b.py", "", "Read a's file, write b's.", "",
        "## Checks", _needle_check("b", b_needle, b_path), "",
    ])


def _make_ab(tmp_path, monkeypatch, *, coder, judge_src=None, knobs=None,
             events=None, reuse=True, a_needle="A = 1", b_needle="X = 1",
             b_path="src/a.py", tag="ab"):
    """The two-part hand-over fixture: same plumbing as _make, on its own repo with
    src/a.py and src/b.py, one coder slot (seats=2) so turns land one at a time."""
    root = tmp_path / ("team-" + tag)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".no-hooks").mkdir(exist_ok=True)
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / ("wts-" + tag)))
    repo = git_repo(tmp_path / ("repo-" + tag), {
        "src/a.py": "A = 1\n",
        "src/b.py": "B = 1\n",
        "tests/test_a.py": "def test_a():\n    assert True\n",
        ".gitignore": "__pycache__/\n"})
    roles = {"team-coder": coder}
    if judge_src is not None:
        roles["team-judge"] = judge_src
    fake = fake_env(tmp_path / tag, roles)
    for name, value in fake.items():
        monkeypatch.setenv(name, value)
    p = plan.parse_plan(_ab_plan_text(a_needle, b_needle, b_path))
    git = gitops.Git(str(root / ".no-hooks"))
    launcher = agents.Launcher([sys.executable, str(FAKE)], str(root), str(repo), 30, 30)
    sessions = agents.Sessions(reuse, 128000, context_of=lambda cwd, sid: None)
    kwargs = {}
    if events is not None:
        kwargs["events"] = events
    run = loop.Run(p, str(root), str(repo), knobs or loop.Knobs(seats=2), launcher,
                   git, sessions=sessions, **kwargs)
    return run, root, pathlib.Path(repo), pathlib.Path(fake["FAKE_SWARM_DIR"])


def _judge_args(fake_dir, pid):
    """The argv of every team-judge call the fake logged against pid's clone."""
    out = []
    for argv in _call_lines(fake_dir):
        if _role_of(argv) != "team-judge" or "-C" not in argv:
            continue
        if os.path.basename(argv[argv.index("-C") + 1]) == pid:
            out.append(argv)
    return out


@nt_skip
def test_request_reopens_ready_owner_and_hands_over(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        if "add X = 1" in prompt:
            with open(os.path.join(cwd, "src", "a.py"), "a") as fh:
                fh.write("X = 1\\n")
    else:
        with open(os.path.join(cwd, "src", "b.py"), "a") as fh:
            fh.write("# b round " + str(call) + "\\n")
        if call == 1:
            return 0, "built b\\nREQUEST: src/a.py | add X = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    events = []
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder,
        events=lambda kind, **fields: events.append((kind, fields)))
    assert run.build() == "ready"
    # the request reopened the ready owner and parked the requester
    assert run.requests_log[0]["disposition"] == "reopened a ready owner"
    assert run.requests_log[0]["from_part"] == "b"
    assert run.requests_log[0]["to_part"] == "a"
    assert ("reopen", {"part": "a", "by": "b"}) in events
    assert run.parts["a"].reopens == 1
    # a's second turn carried the held request and wrote the change
    a2 = (root / "parts" / "a" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "add X = 1" in a2 and prompts.QUOTE_HEAD in a2
    assert "X = 1" in (_clone(root, "a") / "src" / "a.py").read_text(encoding="utf-8")
    # the hand-over filled b's clone and named itself in b's prompt
    assert "X = 1" in (_clone(root, "b") / "src" / "a.py").read_text(encoding="utf-8")
    b2 = (root / "parts" / "b" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "The harness copied the current files of part 'a'" in b2
    assert "- src/a.py" in b2
    assert "They belong to part 'a': read and use them, never edit them." in b2
    assert ("handover", {"part": "b", "owner": "a", "files": 1}) in events
    assert len(run.handovers) == 1
    assert run.handovers[0]["owner"] == "a" and run.handovers[0]["to"] == "b"
    assert run.handovers[0]["paths"] == ["src/a.py"]
    # b's commit holds only the file b owns -- the handed-over file stays uncommitted
    part_b = next(q for q in run.plan.parts if q.id == "b")
    sha = gitops.commit_owned(run.git, str(_clone(root, "b")), part_b, "team: b")
    assert sha
    names = run.git.run(str(_clone(root, "b")), "diff-tree", "-r", "--no-commit-id",
                        "--name-only", sha).split()
    assert names == ["src/b.py"]


@nt_skip
def test_parked_requester_gets_no_judge_and_no_progress_stop(tmp_path, monkeypatch):
    # a writes the needle only on its third turn: b parks (failing, tree unchanged)
    # across rounds 1 and 2 -- neither the judge seat nor the no-progress guard may
    # touch it while it waits.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        if call >= 3 and "add X = 1" in prompt:
            with open(os.path.join(cwd, "src", "a.py"), "a") as fh:
                fh.write("X = 1\\n")
    else:
        if call == 1:
            with open(os.path.join(cwd, "src", "b.py"), "w") as fh:
                fh.write("# b round 1\\n")
        if call <= 2:
            return 0, "REQUEST: src/a.py | add X = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, judge_src=_JUDGE_DIAG)
    assert run.build() == "ready"
    assert run.parts["b"].round == 3                     # two parked rounds, then pass
    assert run.parts["b"].stopped == ""                  # never stopped for no progress
    assert run.parts["a"].reopens == 2
    assert [a for a in _call_lines(fake) if _role_of(a) == "team-judge"] == []


@nt_skip
def test_reopen_cap(tmp_path, monkeypatch):
    # b requests every round and a never writes the needle: two reopens, then the
    # cap -- the third request only records the cap and lets the requester run on.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "b":
        return 0, "REQUEST: src/a.py | add Z = 9 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    events = []
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, b_needle="Z = 9",
        events=lambda kind, **fields: events.append((kind, fields)))
    assert run.build() == "no progress b"
    assert run.parts["a"].reopens == 2
    assert [e for e in events if e[0] == "reopen"] == [("reopen", {"part": "a", "by": "b"}),
                                                        ("reopen", {"part": "a", "by": "b"})]
    got = [d["disposition"] for d in run.requests_log]
    assert got == ["reopened a ready owner", "reopened a ready owner",
                   "owner was ready; reopen cap reached"]
    assert run.parts["a"].ready is True                  # the owner was never stopped


@nt_skip
def test_open_owner_request_hands_over_without_parking(tmp_path, monkeypatch):
    # a is still open when b requests: b keeps running -- judge and all -- and the
    # hand-over happens at b's next turn once a came ready.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        if call >= 2:
            with open(os.path.join(cwd, "src", "a.py"), "a") as fh:
                fh.write("X = 1\\n")
    else:
        if call == 1:
            with open(os.path.join(cwd, "src", "b.py"), "a") as fh:
                fh.write("# b round 1\\n")
            return 0, "built b\\nREQUEST: src/a.py | add X = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, judge_src=_JUDGE_DIAG,
        a_needle="X = 1", b_needle="X = 1")
    assert run.build() == "ready"
    assert len(run.requests_log) == 1
    assert run.requests_log[0]["disposition"] == "delivered to an open owner"
    assert run.parts["b"].waiting_on == set()            # never parked
    assert run.parts["a"].reopens == 0                   # a was open, never reopened
    # the open round was judged normally
    assert _judge_args(fake, "b")
    # b's next turn took the hand-over and saw it in the prompt
    assert "X = 1" in (_clone(root, "b") / "src" / "a.py").read_text(encoding="utf-8")
    b2 = (root / "parts" / "b" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "The harness copied the current files of part 'a'" in b2
    assert "- src/a.py" in b2


@nt_skip
def test_handover_abandoned_when_owner_stops(tmp_path, monkeypatch):
    # a is reopened, then its round-2 self breaks its own check: max_rounds stops a
    # while b waits on it. b must be unparked -- and the run stopped with the owner,
    # so the judge round b was owed while parked never runs: it could not lead to
    # another coder turn.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        if call >= 2:
            with open(os.path.join(cwd, "src", "a.py"), "w") as fh:
                fh.write("GONE = 1\\n")
    else:
        if call == 1:
            with open(os.path.join(cwd, "src", "b.py"), "a") as fh:
                fh.write("# b round 1\\n")
            return 0, "built b\\nREQUEST: src/a.py | add X = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    events = []
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, judge_src=_JUDGE_DIAG,
        knobs=loop.Knobs(seats=2, max_rounds=2),
        events=lambda kind, **fields: events.append((kind, fields)))
    assert run.build() == "round cap a"
    assert run.requests_log[0]["disposition"] == "reopened a ready owner"
    assert run.parts["a"].reopens == 1
    assert run.parts["b"].waiting_on == set()            # unparked by the owner's stop
    assert run.parts["b"].pending_from == set()
    assert ("handover_abandoned", {"parts": ["b"]}) in events
    # the run stopped with the owner: _dispatch starts nothing more, so the judge
    # round b was owed while parked is abandoned with the stop -- queued by nobody,
    # started by nobody
    assert list(run._judge_pending) == []
    assert not _judge_args(fake, "b")
    assert (fake / "coder-calls-b").read_text() == "1"   # b never needed another turn


@nt_skip
def test_deadlock_unpark_after_stop_runs_no_judge(tmp_path, monkeypatch):
    # the pair parks on each other and the run stops while they wait: the deadlock
    # unpark wakes them, writes the event and ends the loop -- a judge queued for a
    # woken part could never lead to another coder turn, so none is queued or run.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if call == 1:
        other = "ui" if pid == "api" else "api"
        return 0, ("REQUEST: src/%s/done.txt | write it | %s needs it"
                   % (other, pid))
    _done(cwd, pid)
    return 0, "built " + pid + " round " + str(call)
'''
    events = []
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder, "team-judge": _JUDGE_DIAG},
        knobs=loop.Knobs(seats=2),
        events=lambda kind, **fields: events.append((kind, fields)))
    original = run._route_requests
    seeded = []

    def route(pid, turn):
        original(pid, turn)
        if not seeded:
            seeded.append(True)
            for waiting, owner in (("api", "ui"), ("ui", "api")):
                run.parts[waiting].waiting_on = {owner}
                run.parts[waiting].pending_from.add(owner)
            run._set_stop("round cap api")      # the run stops while both wait
    run._route_requests = route
    seen = {}

    def go():
        seen["result"] = run.build()

    th = threading.Thread(target=go)
    th.start()
    th.join(timeout=60)
    assert not th.is_alive(), "build() hung on the parked pair under a stop"
    assert seen["result"] == "round cap api"
    assert run.parts["api"].waiting_on == set()     # unparked ...
    assert run.parts["ui"].waiting_on == set()      # ... both of them
    abandoned = [f for k, f in events if k == "handover_abandoned"]
    assert abandoned and set(abandoned[0]["parts"]) == {"api", "ui"}
    assert list(run._judge_pending) == []           # nothing queued ...
    assert [a for a in _call_lines(fake) if _role_of(a) == "team-judge"] == []


@nt_skip
def test_waiting_on_open_owner_is_not_stopped_for_no_progress(tmp_path, monkeypatch):
    # b requests from the still-open a, then changes nothing for two rounds while a
    # keeps working (a lands the needle only on its third turn): b waits on a's work,
    # not its own -- the no-progress stop skips it, and the run comes ready once the
    # hand-over fills b's clone.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        with open(os.path.join(cwd, "src", "a.py"), "a") as fh:
            fh.write("# a round " + str(call) + "\\n")
            if call >= 3:
                fh.write("X = 1\\n")
    else:
        if call == 1:
            with open(os.path.join(cwd, "src", "b.py"), "w") as fh:
                fh.write("# b round 1\\n")
            return 0, "built b\\nREQUEST: src/a.py | add X = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, judge_src=_JUDGE_DIAG,
        a_needle="X = 1", b_needle="X = 1")
    assert run.build() == "ready"
    assert run.parts["b"].stopped == ""             # never stopped for no progress
    assert run.parts["b"].round >= 3                # ran on through the waiting rounds
    assert run.requests_log[0]["disposition"] == "delivered to an open owner"
    assert "X = 1" in (_clone(root, "b") / "src" / "a.py").read_text(encoding="utf-8")


@nt_skip
def test_handover_deadlock_unparks(tmp_path, monkeypatch):
    # two requesters waiting on each other: the loop may not hang. The state is
    # seeded once after the first routing (each part parks only while the other is
    # ready, so the pure routing path cannot produce it), as the fixtures allow.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if call == 1:
        other = "ui" if pid == "api" else "api"
        return 0, ("REQUEST: src/%s/done.txt | write it | %s needs it"
                   % (other, pid))
    _done(cwd, pid)
    return 0, "built " + pid + " round " + str(call)
'''
    events = []
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder, "team-judge": _JUDGE_DIAG},
        knobs=loop.Knobs(seats=2),
        events=lambda kind, **fields: events.append((kind, fields)))
    original = run._route_requests
    seeded = []

    def route(pid, turn):
        original(pid, turn)
        if not seeded:
            seeded.append(True)
            for waiting, owner in (("api", "ui"), ("ui", "api")):
                run.parts[waiting].waiting_on = {owner}
                run.parts[waiting].pending_from.add(owner)
    run._route_requests = route
    seen = {}

    def go():
        seen["result"] = run.build()

    th = threading.Thread(target=go)
    th.start()
    th.join(timeout=60)
    assert not th.is_alive(), "build() hung on the parked pair"
    assert seen["result"] == "ready"
    abandoned = [f for k, f in events if k == "handover_abandoned"]
    assert abandoned and set(abandoned[0]["parts"]) == {"api", "ui"}


@nt_skip
def test_reuse_off_owner_sees_request_in_fresh_prompt(tmp_path, monkeypatch):
    # with session reuse off every turn is a fresh prompt -- the held request must
    # ride it too, and the hand-off line that proves it was written fresh.
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "a":
        if "add WROTE = 1" in prompt:
            with open(os.path.join(cwd, "src", "a.py"), "a") as fh:
                fh.write("WROTE = 1\\n")
    else:
        if call == 1:
            return 0, "READ: nothing\\nREQUEST: src/a.py | add WROTE = 1 | b needs it"
    return 0, "worked on " + pid + " round " + str(call)
'''
    run, root, repo, fake = _make_ab(
        tmp_path, monkeypatch, coder=coder, judge_src=_JUDGE_DIAG,
        a_needle="WROTE = 1", b_needle="A = 1", reuse=False,
        knobs=loop.Knobs(seats=2, reuse=False))
    assert run.build() == "ready"
    a2 = (root / "parts" / "a" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "add WROTE = 1" in a2 and prompts.QUOTE_HEAD in a2
    assert run.parts["a"].requests == []                 # drained into the prompt
    a_calls = [c for c in _call_lines(fake)
               if _role_of(c) == "team-coder"
               and c[c.index("-f") + 1].endswith(os.path.join("a", "turn-2.prompt.md"))]
    assert len(a_calls) == 1 and "--resume" not in a_calls[0]


# ------------------------------------------------------- roles: part-local stops
def _two_part_stop_run(tmp_path, monkeypatch, **knob_kw):
    return _make(tmp_path, monkeypatch,
                 roles={"team-coder": _coder_changes_done(api_n=99, ui_n=1)},
                 knobs=loop.Knobs(max_rounds=2, **knob_kw))


@nt_skip
def test_roles_part_stop_keeps_other_parts_running(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _two_part_stop_run(tmp_path, monkeypatch, roles=True)
    assert run.build() == "parts stopped"
    assert run.parts["ui"].ready is True
    assert run.parts["api"].stopped.startswith("round cap")
    assert run.stop_reason == ""


@nt_skip
def test_non_roles_part_stop_still_stops_run(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _two_part_stop_run(tmp_path, monkeypatch)
    run.build()
    assert run.stop_reason.startswith("round cap")


def test_run_wide_reasons():
    wide = loop.Run._run_wide
    for r in ("budget", "budget seconds", "wall time", "interrupted"):
        assert wide(r)
    for r in ("round cap api", "no progress ui", "re-cut needed x", "error api"):
        assert not wide(r)
