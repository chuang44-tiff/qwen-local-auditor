"""The build team's command (lib/team/cli.py) on the swarm's fake agent: the
exit-code table (dirty tree 13, lock 14, preflight 2, seats 2, refused flags 2), the
knob precedence, the planner draft with its drafted file, --team-clean's refusal of a
live run and removal of a dead one, the dead-run notice, an interrupt that keeps the
clones and releases the lock, and one full pass that publishes the ref.

The agent is tests/fake_swarm_agent.py, named by QA_TEAM_AGENT_CMD as a JSON list;
XDG_CACHE_HOME is pinned into tmp_path (it holds the team root, and with it the run
dirs and the until-done lock), the repositories come from team_fixtures.tiny_repo,
and every plan is written to a tmp file. cli.main is called in-process unless a test
names otherwise."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time

import pytest

from lib import supervisor
from lib.swarm_engine import runlock
from lib.team import cli
from lib.team import plan as plan_rules
from swarm_fixtures import FAKE
from team_fixtures import fake_env, tiny_repo

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PY = sys.executable.replace("\\", "/")
TEST_CMD = "%s -m pytest -q" % PY
DONE_CHECK = ('- [ ] {pid} done -- check: cmd python3 -c "import pathlib,sys; '
              'sys.exit(0 if pathlib.Path(\'src/{pid}/done.txt\').exists() else 1)"')

SKILL_DIR = pathlib.Path(__file__).resolve().parents[1] / "skill" / "local-auditor"


def plan_text(parts=("api", "ui"), test_cmd=None, setup=""):
    lines = ["# Goal", "Make both halves true.", "",
             "# Test command", test_cmd or TEST_CMD, ""]
    if setup:
        lines += ["# Setup", setup, ""]
    lines += ["# Checklist", "- [ ] the suite is green -- check: cmd %s" % TEST_CMD, ""]
    for pid in parts:
        lines += ["# Part: %s" % pid, "Owns: src/%s/" % pid, "",
                  "Make %s true." % pid, "", "## Checks", DONE_CHECK.format(pid=pid), ""]
    return "\n".join(lines)


# --------------------------------------------------------------------- behaviours
_HEAD = '''
import os, pathlib, time

def _calls(d, name):
    f = d / name
    n = int(f.read_text()) if f.exists() else 0
    f.write_text(str(n + 1))
    return n + 1

def _done(cwd, pid):
    with open(os.path.join(cwd, "src", pid, "done.txt"), "w") as fh:
        fh.write("done\\n")
'''

_CODER_DONE_AT = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    need = {"api": {{API_N}}, "ui": {{UI_N}}}.get(pid, 1)
    if call >= need:
        _done(cwd, pid)
    return 0, "worked on " + pid + " round " + str(call)
'''

_CODER_SLEEP = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    time.sleep(30.0)
    return 0, "never reached"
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

_JUDGE_QUIET = _HEAD + '''
def answer(prompt, resumed):
    return 0, "DIAGNOSIS: something upstream never landed\\nCANDIDATES: none"
'''


def _coder_done_at(api_n=1, ui_n=1):
    return (_CODER_DONE_AT.replace("{{API_N}}", str(api_n))
            .replace("{{UI_N}}", str(ui_n)))


def _planner_src(plan_txt):
    return ('PLAN = %r\n'
            '\n'
            'def answer(prompt, resumed):\n'
            '    return 0, "```\\n" + PLAN + "\\n```\\n"\n' % plan_txt)


# ----------------------------------------------------------------------- harness
def _setup(tmp_path, monkeypatch, *, roles=None, txt=None, tag="run"):
    """The environment one command line sees: cache (with the team root inside it),
    worktree root, repo, fake-agent dir and the QA_TEAM_AGENT_CMD that names it.
    The developer's own team/QA names are cleared so a stray QA_TEAM_AGENT cannot
    stand in for the fake agent."""
    cache = tmp_path / ("cache-" + tag)
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    for name in list(os.environ):
        if (name.startswith(("QWEN_TEAM_", "QA_TEAM_"))
                or name in ("QWEN_AGENT_STATE", "QWEN_TEST_TIMEOUT")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / ("wts-" + tag)))
    repo = tiny_repo(tmp_path / ("repo-" + tag))
    fake = fake_env(tmp_path / tag, roles or {})
    monkeypatch.setenv("FAKE_SWARM_DIR", fake["FAKE_SWARM_DIR"])
    monkeypatch.setenv("FAKE_SWARM_SLEEP", "0")
    monkeypatch.setenv("QA_TEAM_AGENT_CMD", json.dumps([sys.executable, str(FAKE)]))
    plan_file = tmp_path / ("plan-%s.md" % tag)
    plan_file.write_text(txt if txt is not None else plan_text(), encoding="utf-8")
    return repo, pathlib.Path(fake["FAKE_SWARM_DIR"]), plan_file, cache


def _team_argv(repo, plan_file, *extra):
    return ["--team", str(plan_file), "-C", str(repo)] + [str(x) for x in extra]


def _team_dir(cache):
    return pathlib.Path(cache) / "qwen-agent" / "team"


def _lock_dir(repo):
    return os.path.join(supervisor.repo_state_dir(str(repo)), "lock")


# ----------------------------------------------------------------- usage and knobs
def test_knob_precedence():
    def flags(**kw):
        base = dict.fromkeys(("max_rounds", "repair_cap", "budget_tokens", "wall_time",
                              "seats", "judge_timeout", "judge_candidates",
                              "turn_timeout", "reuse", "context_ceiling"))
        base.update(kw)
        return argparse.Namespace(**base)
    assert cli.resolve_knobs(flags(), {"QWEN_TEAM_MAX_ROUNDS": "3"}).max_rounds == 3
    assert cli.resolve_knobs(flags(max_rounds=5),
                             {"QWEN_TEAM_MAX_ROUNDS": "3"}).max_rounds == 5
    assert cli.resolve_knobs(flags(), {}).max_rounds == 8
    assert cli.resolve_knobs(flags(), {"QWEN_TEAM_REUSE": "off"}).reuse is False
    # a typed flag reaches the knob through the grammar too: the dashed options
    # must land on the underscored Args fields, and win over the config values
    parsed = cli.parse_args(["--team", "p.md", "--max-rounds", "5", "--wall-time", "20m",
                             "--judge-timeout", "90s", "--turn-timeout", "2h"])
    knobs = cli.resolve_knobs(parsed, {"QWEN_TEAM_WALL_TIME": "10m",
                                       "QWEN_TEAM_JUDGE_TIMEOUT": "60",
                                       "QWEN_TEAM_TURN_TIMEOUT": "300",
                                       "QWEN_TEAM_MAX_ROUNDS": "3"})
    assert (knobs.max_rounds, knobs.wall_time) == (5, 1200)
    assert (knobs.judge_timeout, knobs.turn_timeout) == (90, 7200)


def test_seats_range(tmp_path, monkeypatch):
    repo, _fake, plan_file, _cache = _setup(tmp_path, monkeypatch)
    assert cli.main(_team_argv(repo, plan_file, "--seats", "1")) == 2
    assert cli.main(_team_argv(repo, plan_file, "--seats", "6")) == 2


def test_refused_flags(tmp_path, monkeypatch):
    repo, _fake, plan_file, _cache = _setup(tmp_path, monkeypatch)
    assert cli.main(_team_argv(repo, plan_file, "--allow-dirty")) == 2
    assert cli.main(_team_argv(repo, plan_file, "-t", "x")) == 2


def test_duration_parse():
    assert cli.parse_duration("90") == 90
    assert cli.parse_duration("20m") == 1200
    assert cli.parse_duration("8h") == 28800
    assert cli.parse_duration("0") == 0
    with pytest.raises(ValueError):
        cli.parse_duration("x")


def test_exit_code_mapping():
    table = {"pass": 0,
             "error: the coder job raised": 8, "error api": 8,
             "round cap api": 11, "budget": 11, "wall time": 11,
             "no progress api": 12,
             "dirty tree": 13,
             "locked": 14,
             "merge conflict: part 'api' does not merge cleanly": 15,
             "integration failure maps to no part: all.1": 15,
             "repair cap": 15,
             "checks modified the source": 15,
             "final verify failed: api.1": 15,
             "setup failed scratch": 15,
             "setup failed api": 2,
             "interrupted": 130}
    for outcome, want in table.items():
        assert cli.exit_code(outcome) == want, outcome


# ------------------------------------------------------------------ usage edges
def test_usage_errors(tmp_path, monkeypatch):
    assert cli.main([]) == 2
    assert cli.main(["--team"]) == 2                       # no PLAN, no --goal
    assert cli.main(["--team", "a", "b"]) == 2             # two positionals
    assert cli.main(["--team", "--goal", "g", "a"]) == 2   # goal AND a PLAN
    assert cli.main(["--team", "--goal", "g", "--goal", "h", "-C", "."]) == 2
    assert cli.main(["--team-clean"]) == 2                 # no RUN
    assert cli.main(["bogus"]) == 2
    assert cli.main(["--team", "plan.md", "--nope"]) == 2  # unknown option
    assert cli.main(["--team", "plan.md", "--max-rounds", "x"]) == 2
    assert cli.main(["--team", "plan.md", "--wall-time", "1.5h"]) == 2
    assert cli.main(["--team", "plan.md", "--reuse", "maybe"]) == 2
    assert cli.main(["--team", "plan.md", "-C"]) == 2      # value missing
    repo, _fake, _pf, _cache = _setup(tmp_path, monkeypatch)
    odd = tmp_path / "odd-plan.md"
    odd.write_bytes(b"# Goal\nbroken \xff bytes\n")         # not decodable text
    assert cli.main(_team_argv(repo, odd)) == 2
    empty = tmp_path / "empty-plan.md"
    empty.write_text("", encoding="utf-8")                  # parses as no sections
    assert cli.main(_team_argv(repo, empty)) == 2
    assert cli.main(_team_argv(repo, tmp_path)) == 2        # plan path is a directory


def test_bad_config_value_names_variable(tmp_path, monkeypatch, capsys):
    repo, _fake, plan_file, _cache = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("QWEN_TEAM_MAX_ROUNDS", "abc")
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_MAX_ROUNDS" in capsys.readouterr().err
    monkeypatch.delenv("QWEN_TEAM_MAX_ROUNDS")
    monkeypatch.setenv("QWEN_TEAM_WALL_TIME", "soon")
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_WALL_TIME" in capsys.readouterr().err
    monkeypatch.delenv("QWEN_TEAM_WALL_TIME")
    monkeypatch.setenv("QWEN_TEST_TIMEOUT", "fast")
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEST_TIMEOUT" in capsys.readouterr().err
    monkeypatch.delenv("QWEN_TEST_TIMEOUT")
    monkeypatch.setenv("QWEN_TEAM_SEATS", "")           # set-but-empty is a bad value
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_SEATS" in capsys.readouterr().err
    monkeypatch.setenv("QWEN_TEAM_SEATS", "9")           # out of range is bad too
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_SEATS" in capsys.readouterr().err


def test_run_root_collision(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setattr(cli.time, "strftime", lambda fmt, *a: "20260101T000000Z")
    first = cli._new_run_root()
    second = cli._new_run_root()
    third = cli._new_run_root()
    assert os.path.basename(first) == "20260101T000000Z"
    assert os.path.basename(second) == "20260101T000000Z-2"
    assert os.path.basename(third) == "20260101T000000Z-3"
    assert first != second != third


# ------------------------------------------------------------- dirty tree, locks
def test_dirty_tree_refused(tmp_path, monkeypatch):
    repo, _fake, plan_file, _cache = _setup(tmp_path, monkeypatch)
    (repo / "junk.txt").write_text("uncommitted\n", encoding="utf-8")
    assert cli.main(_team_argv(repo, plan_file)) == 13


def test_locked_by_until_done(tmp_path, monkeypatch, capsys):
    repo, _fake, plan_file, _cache = _setup(tmp_path, monkeypatch)
    lock = _lock_dir(repo)
    os.makedirs(lock)
    assert cli.main(_team_argv(repo, plan_file)) == 14
    assert lock in capsys.readouterr().err
    assert os.path.isdir(lock)                       # not ours to remove


def test_lock_released_after_run(tmp_path, monkeypatch):
    # the tag carries a space: every derived path (cache, repo, plan, root) does too
    repo, _fake, plan_file, _cache = _setup(
        tmp_path, monkeypatch, roles={"team-coder": _coder_done_at()}, tag="a run")
    assert cli.main(_team_argv(repo, plan_file)) == 0
    assert not os.path.exists(_lock_dir(repo))


# ---------------------------------------------------- preflight, planner, cleanup
def test_preflight_rejects_missing_test_cmd(tmp_path, monkeypatch):
    repo, fake, plan_file, _cache = _setup(
        tmp_path, monkeypatch, txt=plan_text(test_cmd="nonexistent-cmd-xyz"))
    assert cli.main(_team_argv(repo, plan_file)) == 2
    calls = fake / "calls.jsonl"
    assert not calls.exists() or not calls.read_text().strip()


def test_goal_drafts_plan_and_runs_nothing(tmp_path, monkeypatch, capsys):
    repo, fake, _pf, cache = _setup(
        tmp_path, monkeypatch, roles={"team-planner": _planner_src(plan_text())})
    rc = cli.main(["--team", "--goal", "Make both halves true.", "-C", str(repo)])
    assert rc == 0
    runs = [p for p in _team_dir(cache).iterdir() if p.is_dir()]
    assert len(runs) == 1
    root = runs[0]
    assert (root / "plan.md").is_file()
    assert plan_rules.parse_plan((root / "plan.md").read_text(encoding="utf-8"))
    assert (root / "drafted").is_file()
    assert not (root / "clones").exists()
    assert not os.path.exists(_lock_dir(repo))       # never even made
    out = capsys.readouterr().out.splitlines()
    assert out and out[-1] == "plan: %s" % (root / "plan.md")
    calls = [json.loads(x) for x in (fake / "calls.jsonl").read_text().splitlines()]
    roles = [pathlib.Path(a[a.index("--role-file") + 1]).stem for a in calls]
    assert roles == ["team-planner"]                 # the planner, nothing else
    # a goal carrying a lone surrogate (bytes that are not valid UTF-8, as argv can
    # deliver them) still reaches the planner: the prompt is written as safe text
    assert cli.main(["--team", "--goal", "Make \udcff halves true.",
                     "-C", str(repo)]) == 0
    assert len([p for p in _team_dir(cache).iterdir() if p.is_dir()]) == 2


def test_goal_empty_result(tmp_path, monkeypatch, capsys):
    empty = ("def answer(prompt, resumed):\n    return 0, '   '\n")
    repo, _fake, _pf, cache = _setup(tmp_path, monkeypatch, roles={"team-planner": empty})
    rc = cli.main(["--team", "--goal", "Whatever.", "-C", str(repo)])
    assert rc == 2
    assert "no plan" in capsys.readouterr().err
    runs = [p for p in _team_dir(cache).iterdir() if p.is_dir()]
    assert len(runs) == 1
    assert not (runs[0] / "plan.md").exists()      # nothing to keep: no answer came


def test_team_clean_refuses_live_and_removes_dead(tmp_path, monkeypatch, capsys):
    _repo, _fake, _pf, cache = _setup(tmp_path, monkeypatch)
    team = _team_dir(cache)
    team.mkdir(parents=True, exist_ok=True)
    run_dir = team / "20260101T000000Z"
    run_dir.mkdir()
    runlock.acquire(str(run_dir))
    try:
        assert cli.main(["--team-clean", "20260101T000000Z"]) == 2
        assert "run is still live" in capsys.readouterr().err
        assert run_dir.is_dir()
    finally:
        runlock.release(str(run_dir))
    assert cli.main(["--team-clean", "20260101T000000Z"]) == 0
    assert not run_dir.exists()
    assert "removed " in capsys.readouterr().out
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep.txt").write_text("x\n", encoding="utf-8")
    assert cli.main(["--team-clean", str(outside)]) == 2
    assert outside.is_dir() and (outside / "keep.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="needs symlink(2)")
def test_team_clean_refuses_escapes(tmp_path, monkeypatch):
    _repo, _fake, _pf, cache = _setup(tmp_path, monkeypatch)
    team = _team_dir(cache)
    team.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x\n", encoding="utf-8")
    link = team / "link-run"
    link.symlink_to(victim, target_is_directory=True)
    assert cli.main(["--team-clean", "link-run"]) == 2     # not a child of the root
    assert victim.is_dir() and (victim / "keep.txt").exists() and link.is_symlink()
    deep = team / "real-run" / "deep"
    deep.mkdir(parents=True)
    assert cli.main(["--team-clean", "real-run/deep"]) == 2   # not a DIRECT child
    assert deep.is_dir()
    assert cli.main(["--team-clean", ".."]) == 2              # leaves the root
    assert team.is_dir()
    assert cli.main(["--team-clean", "no-such-run"]) == 2     # nothing there to remove
    assert team.is_dir()
    assert cli.main(["--team-clean", "real-run"]) == 0         # the plain child goes
    assert not deep.exists()


def test_dead_run_notice(tmp_path, monkeypatch, capsys):
    repo, _fake, plan_file, cache = _setup(
        tmp_path, monkeypatch, txt=plan_text(test_cmd="nonexistent-cmd-xyz"))
    argv = _team_argv(repo, plan_file)
    assert cli.main(argv) == 2                       # the failed run keeps its dir
    team = _team_dir(cache)
    kept = sorted(p.name for p in team.iterdir() if p.is_dir())
    assert len(kept) == 1
    (team / "drafted-run").mkdir()
    (team / "drafted-run" / "drafted").write_text("drafted\n", encoding="utf-8")
    (team / "passed-run").mkdir()
    (team / "passed-run" / "report.md").write_text("# Team run\n\nstop: pass\n\n",
                                                   encoding="utf-8")
    capsys.readouterr()
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert "team: kept run %s" % (team / kept[0]) in err
    assert "qwen-agent --team-clean %s" % kept[0] in err
    assert "drafted-run" not in err
    assert "passed-run" not in err


# ----------------------------------------------------------------- interrupt, pass
@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_interrupt_keeps_clones_and_releases_lock(tmp_path):
    repo = tiny_repo(tmp_path / "repo")
    fake = fake_env(tmp_path / "f", roles={"team-coder": _CODER_SLEEP})
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(plan_text(parts=("api",)), encoding="utf-8")
    cache = tmp_path / "cache"
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(SKILL_DIR),
                "XDG_CACHE_HOME": str(cache),
                "QWEN_TEST_WORKTREES": str(tmp_path / "wts"),
                "FAKE_SWARM_DIR": fake["FAKE_SWARM_DIR"],
                "FAKE_SWARM_SLEEP": "0",
                "QWEN_WATCH": "0",
                "QA_TEAM_AGENT_CMD": json.dumps([sys.executable, str(FAKE)])})
    for name in list(env):
        if (name.startswith(("QWEN_TEAM_", "QA_TEAM_"))
                or name in ("QWEN_AGENT_STATE", "QWEN_TEST_TIMEOUT")) \
                and name != "QA_TEAM_AGENT_CMD":
            env.pop(name, None)
    argv = json.dumps(["--team", str(plan_file), "-C", str(repo)])
    script = ("import json, sys; from lib.team import cli; "
              "sys.exit(cli.main(json.loads(sys.argv[1])))")
    p = subprocess.Popen([sys.executable, "-c", script, argv], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         encoding="utf-8", errors="replace")
    calls = pathlib.Path(fake["FAKE_SWARM_DIR"]) / "calls.jsonl"
    deadline = time.time() + 60
    while not calls.exists() or not calls.read_text().strip():
        if p.poll() is not None or time.time() > deadline:
            p.kill()
            pytest.fail("the coder turn never started")
        time.sleep(0.05)
    os.kill(p.pid, signal.SIGINT)
    try:
        rc = p.wait(timeout=40)
    except subprocess.TimeoutExpired:
        p.kill()
        pytest.fail("no exit within 40 s of SIGINT")
    assert rc == 130
    runs = [d for d in _team_dir(cache).iterdir() if d.is_dir()]
    assert len(runs) == 1
    assert (runs[0] / "clones" / "api").is_dir()    # kept for the human
    text = (runs[0] / "report.md").read_text(encoding="utf-8")
    assert "unverified" in text
    assert not os.path.exists(_lock_dir(repo))


def test_end_to_end_pass(tmp_path, monkeypatch, capsys):
    repo, fake, plan_file, cache = _setup(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=2),
               "team-judge": _JUDGE_QUIET})
    assert cli.main(_team_argv(repo, plan_file)) == 0
    out = capsys.readouterr().out.splitlines()
    runs = [p for p in _team_dir(cache).iterdir() if p.is_dir()]
    assert len(runs) == 1
    run_id = runs[0].name
    assert "ref: refs/heads/qla-team/%s" % run_id in out
    assert out[-1] == "report: %s" % (runs[0] / "report.md")
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q",
                        "refs/heads/qla-team/%s" % run_id],
                       capture_output=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stderr
    # every loop event landed in <root>/events.jsonl as a JSON line, swarm-shaped
    # where the page folds (a turn is a unit that starts and finishes), and the
    # preflight clone (and its .base) came back out on the way through
    events = [json.loads(x) for x in
              (runs[0] / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {"clone", "unit_start", "unit_done", "checks", "ready"} \
        <= {e["kind"] for e in events}
    assert not (runs[0] / "preflight").exists()
    assert not (runs[0] / "preflight.base").exists()
    calls = [json.loads(x) for x in (fake / "calls.jsonl").read_text().splitlines()]
    roles = [pathlib.Path(a[a.index("--role-file") + 1]).stem for a in calls]
    assert "team-judge" in roles                    # round 1 failed: the judge ran


def test_cli_prints_partial_ref(tmp_path, monkeypatch, capsys):
    # a build stop keeps its work on <run id>-partial: the command prints it as a
    # partial ref -- never as the verified "ref: ..." line -- before the report line,
    # and the exit code is still the stop's own (11)
    repo, _fake, plan_file, cache = _setup(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET})
    assert cli.main(_team_argv(repo, plan_file, "--max-rounds", "2")) == 11
    out = capsys.readouterr().out.splitlines()
    runs = [p for p in _team_dir(cache).iterdir() if p.is_dir()]
    assert len(runs) == 1
    run_id = runs[0].name
    partial = "partial ref: refs/heads/qla-team/%s-partial (unverified)" % run_id
    assert partial in out
    assert not any(line.startswith("ref: ") for line in out)      # never the pass form
    report_line = "report: %s" % (runs[0] / "report.md")
    assert out.index(partial) < out.index(report_line)
    assert out[-1] == report_line
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q",
                        "refs/heads/qla-team/%s-partial" % run_id],
                       capture_output=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stderr


# ------------------------------------------------------------ judge timeout range
def test_judge_timeout_zero_refused(tmp_path, monkeypatch, capsys):
    # 0 is not "off" for the judge: it would reach the child as --timeout 0 and
    # every judge turn would die at launch, so the command refuses it up front.
    # The tag carries a space: every derived path does too, and the refusal is
    # pure parsing -- it must make no run dir and take no lock
    repo, _fake, plan_file, cache = _setup(tmp_path, monkeypatch, tag="judge 0")
    assert cli.main(_team_argv(repo, plan_file, "--judge-timeout", "0")) == 2
    assert "--judge-timeout" in capsys.readouterr().err
    assert cli.main(_team_argv(repo, plan_file, "--judge-timeout", "0s")) == 2
    assert "--judge-timeout" in capsys.readouterr().err
    # unit suffixes that multiply out to zero are refused just like the bare 0
    assert cli.main(_team_argv(repo, plan_file, "--judge-timeout", "0m")) == 2
    assert "--judge-timeout" in capsys.readouterr().err
    assert cli.main(_team_argv(repo, plan_file, "--judge-timeout", "0h")) == 2
    assert "--judge-timeout" in capsys.readouterr().err
    # past the int conversion limit the digits die as a duration error, not a traceback
    assert cli.main(_team_argv(repo, plan_file, "--judge-timeout", "9" * 5000)) == 2
    assert "--judge-timeout" in capsys.readouterr().err
    assert not _team_dir(cache).exists()             # refused before any run began
    assert not os.path.exists(_lock_dir(repo))
    # 1 second is the smallest legal value and reaches the knob untouched
    parsed = cli.parse_args(_team_argv(repo, plan_file, "--judge-timeout", "1"))
    assert cli.resolve_knobs(parsed, {}).judge_timeout == 1


def test_judge_timeout_zero_config_refused(tmp_path, monkeypatch, capsys):
    repo, _fake, plan_file, cache = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("QWEN_TEAM_JUDGE_TIMEOUT", "0")
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_JUDGE_TIMEOUT" in capsys.readouterr().err
    # an undecodable byte (surrogateescape as argv/env can deliver) names the
    # variable through the duration grammar's %r, which escapes it safely
    monkeypatch.setenv("QWEN_TEAM_JUDGE_TIMEOUT", "\udcff")
    assert cli.main(_team_argv(repo, plan_file)) == 2
    assert "QWEN_TEAM_JUDGE_TIMEOUT" in capsys.readouterr().err
    # the refusal is pure knob resolution: no run dir, no lock taken
    assert not _team_dir(cache).exists()
    assert not os.path.exists(_lock_dir(repo))
    # the config range check reads the duration grammar too, and an explicit
    # flag still outranks a refused config value (flag > config > default)
    with pytest.raises(cli.CliError) as exc:
        cli.resolve_knobs(argparse.Namespace(**dict.fromkeys(
            ("max_rounds", "repair_cap", "budget_tokens", "wall_time", "seats",
             "judge_timeout", "judge_candidates", "turn_timeout", "reuse",
             "context_ceiling"))),
            {"QWEN_TEAM_JUDGE_TIMEOUT": "0s"})
    assert "QWEN_TEAM_JUDGE_TIMEOUT" in str(exc.value)
    typed = cli.parse_args(_team_argv(repo, plan_file, "--judge-timeout", "90"))
    assert cli.resolve_knobs(typed, {"QWEN_TEAM_JUDGE_TIMEOUT": "0"}).judge_timeout == 90


def test_zero_still_valid_for_turn_and_wall():
    # the two other zeros keep their meanings: turn 0 = the launcher default,
    # wall 0 = off; only the judge timeout is range-checked
    parsed = cli.parse_args(["--team", "p.md", "--turn-timeout", "0",
                             "--wall-time", "0"])
    knobs = cli.resolve_knobs(parsed, {})
    assert (knobs.turn_timeout, knobs.wall_time) == (0, 0)


def test_roles_flag_parsed():
    a = cli.parse_args(["--team", "plan.md", "--roles"])
    assert a.roles is True


def test_roles_knob_defaults():
    k = cli.resolve_knobs(cli.parse_args(["--team", "p.md", "--roles"]), {})
    assert (k.roles, k.audit_cap, k.stuck_after, k.debug_episodes) == (True, 2, 2, 2)
    assert (k.budget_seconds, k.rescue, k.rescue_cap, k.reopen_cap) == (0, "", 0, 2)


def test_roles_off_by_default():
    k = cli.resolve_knobs(cli.parse_args(["--team", "p.md"]), {})
    assert k.roles is False and k.rescue == ""


def test_roles_knobs_from_env():
    k = cli.resolve_knobs(cli.parse_args(["--team", "p.md", "--roles"]),
                          {"QWEN_TEAM_AUDIT_CAP": "0", "QWEN_TEAM_BUDGET_SECONDS": "2h"})
    assert k.audit_cap == 0 and k.budget_seconds == 7200


def test_roles_knob_ranges():
    args = cli.parse_args(["--team", "p.md", "--roles"])
    with pytest.raises(cli.CliError):
        cli.resolve_knobs(args, {"QWEN_TEAM_STUCK_AFTER": "0"})
    with pytest.raises(cli.CliError):
        cli.resolve_knobs(args, {"QWEN_TEAM_RESCUE_CAP": "-1"})


def test_rescue_takes_model():
    a = cli.parse_args(["--team", "p.md", "--roles", "--rescue", "opus"])
    assert a.rescue == "opus"
    assert cli.resolve_knobs(a, {}).rescue == "opus"


def test_roles_and_rescue_refused_with_goal():
    for extra in (["--roles"], ["--rescue", "opus"]):
        with pytest.raises(cli.CliError):
            cli.parse_args(["--team", "--goal", "x"] + extra)


def test_roles_knob_flags_beat_config():
    a = cli.parse_args(["--team", "p.md", "--roles", "--audit-cap", "0",
                        "--budget-seconds", "30m", "--rescue-cap", "3"])
    k = cli.resolve_knobs(a, {"QWEN_TEAM_AUDIT_CAP": "5"})
    assert (k.audit_cap, k.budget_seconds, k.rescue_cap) == (0, 1800, 3)


def test_exit_code_roles_stops_are_11():
    for out in ("parts stopped", "re-cut needed api", "reopen cap api",
                "debug episodes api", "budget seconds"):
        assert cli.exit_code(out) == 11, out


def test_rescue_without_roles_is_a_usage_error():
    with pytest.raises(cli.CliError):
        cli.parse_args(["--team", "p.md", "--rescue", "opus"])


def test_native_path_takes_git_bash_spellings():
    # the launcher passes argv verbatim: on Windows a typed /c/x reaches the cli as is
    if os.name != "nt":
        for p in ("/c/work/plan.md", "/tmp/x", "plan.md"):
            assert cli.native_path(p) == p
        return
    assert cli.native_path("/c/work/plan.md").replace("\\", "/").lower() == \
        "c:/work/plan.md"
    assert cli.native_path("plan.md") == "plan.md"
    assert cli.native_path("C:\\work\\plan.md") == "C:\\work\\plan.md"
    args = cli.parse_args(["--team", "/d/r/plan.md", "-C", "/d/r"])
    assert args.plan.replace("\\", "/").lower() == "d:/r/plan.md"
    assert args.repo_dir.replace("\\", "/").lower().rstrip("/") == "d:/r"
