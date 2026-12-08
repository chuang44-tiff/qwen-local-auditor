"""The role team's state machine: the pure scheduler and stuck detector, and a few
builds on the fake agent for round counting and owned-tree no-progress."""
from __future__ import annotations

import os
import shutil
import types

import pytest

from lib.team import loop, roles
from test_team_loop import _HEAD, _coder_changes_done, _make, nt_skip

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _plan(*pids):
    return types.SimpleNamespace(parts=[types.SimpleNamespace(id=p) for p in pids])


def _parts(**states):
    out = {}
    for pid, state in states.items():
        out[pid] = loop.PartState(pid, "/x/" + pid, "base")
        out[pid].state = state
    return out


def test_next_job_priority_order():
    parts = _parts(a="open", b="green-pending-audit", c="open", d="open")
    parts["c"].stuck = True
    parts["d"].busy = "debugging"
    parts["d"].d2_pending = True
    jobs = roles.next_job(parts, _plan("a", "b", "c", "d"), 4, 0)
    assert jobs == [("debugger2", "d"), ("debugger", "c"), ("auditor", "b"),
                    ("coder", "a")]


def test_second_debugger_never_preempted():
    parts = _parts(a="open", b="green-pending-audit", c="open")
    parts["c"].busy = "debugging"
    parts["c"].d2_pending = True
    parts["a"].stuck = True
    assert roles.next_job(parts, _plan("a", "b", "c"), 1, 0) == [("debugger2", "c")]


def test_coders_ordered_by_round_then_index():
    parts = _parts(a="open", b="open", c="open")
    parts["a"].round, parts["b"].round, parts["c"].round = 2, 1, 1
    jobs = roles.next_job(parts, _plan("a", "b", "c"), 3, 0)
    assert jobs == [("coder", "b"), ("coder", "c"), ("coder", "a")]
    assert roles.next_job(parts, _plan("a", "b", "c"), 2, 0) == jobs[:2]


def test_one_job_per_part():
    parts = _parts(a="open", b="green", c="open")
    parts["a"].stuck = True
    parts["b"].pending_syncs = [("a", "tree")]
    parts["c"].busy = "coding"
    jobs = roles.next_job(parts, _plan("a", "b", "c"), 5, 5)
    assert jobs == [("debugger", "a"), ("recheck", "b")]
    assert len({pid for _k, pid in jobs}) == len(jobs)
    assert roles.next_job(parts, _plan("a", "b", "c"), 5, 0) == [("debugger", "a")]


def _st():
    return loop.PartState("a", "/x/a", "base")


def test_stuck_after_two_same_check():
    st = _st()
    f = frozenset({"a.1"})
    assert roles.update_stuck(st, f, frozenset(), False, 2) is False
    assert roles.update_stuck(st, f, f, False, 2) is True
    assert st.stuck_streak == 2


def test_stuck_resets_on_shrink():
    st = _st()
    ab, a = frozenset({"a.1", "a.2"}), frozenset({"a.1"})
    roles.update_stuck(st, ab, frozenset(), False, 2)
    assert roles.update_stuck(st, a, ab, False, 2) is False
    assert st.stuck_streak == 0
    assert roles.update_stuck(st, frozenset(), a, False, 2) is False
    assert st.stuck_streak == 0


def test_request_blocked_not_stuck():
    st = _st()
    f = frozenset({"a.1"})
    roles.update_stuck(st, f, frozenset(), False, 2)
    assert roles.update_stuck(st, f, f, True, 2) is False
    assert st.stuck_streak == 1


@nt_skip
def test_count_round_false_keeps_round(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done(1, 1)},
        knobs=loop.Knobs(roles=True))
    assert run.build() == "ready"
    st = run.parts["api"]
    assert st.ready and st.state == "green"
    before = st.round
    run.check_part("api", count_round=False)
    assert st.round == before
    run.check_part("api")
    assert st.round == before + 1


@nt_skip
def test_no_progress_ignores_synced_files(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    return 0, "thinking"
'''
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder},
        knobs=loop.Knobs(roles=True, max_rounds=6))
    real = run.check_part
    n = {"i": 0}

    def with_sync(pid, count_round=True):
        if pid == "api":                     # a peer's files arrive between rounds
            n["i"] += 1
            d = os.path.join(run.parts["api"].clone, "src", "ui")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "synced%d.txt" % n["i"]), "w") as fh:
                fh.write("peer\n")
        return real(pid, count_round=count_round)
    run.check_part = with_sync
    run.build()
    assert run.parts["api"].stopped == "no progress api"
    assert run.parts["api"].state == "stopped"
    assert run.parts["api"].round == 2


@nt_skip
def test_stuck_part_with_episodes_left_still_ends_stopped(tmp_path, monkeypatch):
    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    out = pathlib.Path(cwd) / "src" / pid
    out.mkdir(parents=True, exist_ok=True)
    (out / ("edit%d.txt" % call)).write_text("x")      # edits, but never done.txt
    return 0, "edited " + pid
'''
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": coder},
        knobs=loop.Knobs(roles=True, max_rounds=4))
    result = run.build()
    for pid in ("api", "ui"):
        st = run.parts[pid]
        assert st.stopped and st.state == "stopped"
        assert st.stopped.startswith(("round cap", "no progress"))
    assert result == "parts stopped"


# ----------------------------------------------- manifests and Setup on sync (task 9)
def _setup_plan(log, owns="src/{pid}/, pyproject.toml, uv.lock"):
    from test_team_loop import plan_text
    cmd = ('python3 -c "import os; open(r\'%s\', \'a\').write(\'x\'); '
           'p = \'pyproject.toml\'; '
           'bad = os.path.exists(p) and \'bad\' in open(p).read(); '
           'open(\'uv.lock\', \'w\').write(\'lock\') if os.path.exists(p) else None; '
           'print(\'manifest is bad\') if bad else None; '
           'raise SystemExit(1 if bad else 0)"' % log)
    text = plan_text(parts=("api", "ui"), setup=cmd)
    return text.replace("Owns: src/api/", "Owns: " + owns.format(pid="api"), 1)


def _runs(log):
    return len(log.read_text()) if log.exists() else 0


@nt_skip
def test_setup_reruns_on_manifest_change(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9),
        plan_txt=_setup_plan(log))
    assert run.build() == "ready"
    n = _runs(log)
    assert n >= 2                                    # one per clone at creation
    run._maybe_setup("api", ["src/api/a.py"])
    assert _runs(log) == n                           # an ordinary source file: no re-run
    run._maybe_setup("api", ["web/pyproject.toml"])
    assert _runs(log) == n + 1
    run._maybe_setup("api", ["x/Cargo.lock"])
    assert _runs(log) == n + 2
    assert loop.needs_setup(["a/requirements.txt"]) and not loop.needs_setup(["a.py"])
    assert not loop.needs_setup([])


_MANIFEST_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api":
        with open(os.path.join(cwd, "pyproject.toml"), "w") as fh:
            fh.write("bad\\n" if call == 1 else "good\\n")
    os.makedirs(os.path.join(cwd, "src", pid), exist_ok=True)
    _done(cwd, pid)
    return 0, "wrote " + pid
'''


@nt_skip
def test_setup_failure_is_a_failing_check(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    seen = []
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _MANIFEST_CODER},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9),
        plan_txt=_setup_plan(log), events=lambda k, **f: seen.append((k, f)))
    assert run.build() == "ready"                    # never an abort; the coder fixed it
    api_checks = [f["failing"] for k, f in seen if k == "checks" and f["part"] == "api"]
    assert api_checks[0] == ["setup"]                # round 1: only the setup failed
    assert api_checks[-1] == []
    assert run.parts["api"].round == 2
    assert not run.parts["api"].setup_failed


@nt_skip
def test_setup_failure_counts_toward_stuck(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    bad = _MANIFEST_CODER.replace('"bad\\n" if call == 1 else "good\\n"', '"bad\\n"')
    assert bad != _MANIFEST_CODER
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": bad},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=2, max_rounds=3),
        plan_txt=_setup_plan(log))
    assert run.build() != "ready"                    # a stop reason, not a crash
    assert run.parts["api"].failing == frozenset({"setup"})
    assert "manifest is bad" in run.parts["api"].last_output


@nt_skip
def test_regenerated_lockfile_kept_only_when_owned(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9),
        plan_txt=_setup_plan(log))
    assert run.build() == "ready"
    api, ui = run.parts["api"].clone, run.parts["ui"].clone
    for clone in (api, ui):
        with open(os.path.join(clone, "pyproject.toml"), "w") as fh:
            fh.write("good\n")
    run._maybe_setup("api", ["pyproject.toml"])      # api owns pyproject.toml and uv.lock
    run._maybe_setup("ui", ["pyproject.toml"])       # ui owns neither
    assert os.path.exists(os.path.join(api, "uv.lock"))
    assert not os.path.exists(os.path.join(ui, "uv.lock"))


def test_owned_manifest_edit_survives_enforce_ownership(tmp_path):
    from lib.team import gitops, plan as P
    from team_fixtures import tiny_repo
    git = gitops.Git(str(tmp_path))
    (tmp_path / "h").mkdir()
    repo = tiny_repo(tmp_path / "repo")
    import subprocess
    (repo / "pyproject.toml").write_text("[x]\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=n",
                    "commit", "-qm", "pp"], check=True)
    text = ("# Goal\nG\n\n# Test command\npython3 -m pytest -q\n\n# Checklist\n"
            "- [ ] ok -- check: cmd python3 -c \"pass\"\n\n"
            "# Part: a\nOwns: src/api/, pyproject.toml\n\nx\n\n## Checks\n"
            "- [ ] ok -- check: cmd python3 -c \"pass\"\n\n"
            "# Part: b\nOwns: src/ui/\n\nx\n\n## Checks\n"
            "- [ ] ok -- check: cmd python3 -c \"pass\"\n")
    plan = P.parse_plan(text)
    for roles_mode, kept in ((True, True), (False, False)):
        dest = str(tmp_path / ("c%s" % roles_mode))
        base = gitops.make_clone(git, str(repo), dest)
        idx = str(tmp_path / ("i%s" % roles_mode))
        before = gitops.tree_of(git, dest, idx)
        with open(os.path.join(dest, "pyproject.toml"), "w") as fh:
            fh.write("[y]\n")
        after = gitops.snapshot(git, dest, base, idx)
        part = plan.parts[0]
        findings = gitops.enforce_ownership(git, dest, part, plan, before, after, base,
                                            base, manifest_exempt=roles_mode)
        text_now = open(os.path.join(dest, "pyproject.toml")).read()
        assert (text_now == "[y]\n") is kept
        assert bool(findings) is (not kept)


def _cause_plan(log):
    from test_team_loop import plan_text
    cmd = ('python3 -c "import os; open(r\'%s\', \'a\').write(\'x\'); '
           'raise SystemExit(1 if os.path.exists(\'pyproject.toml\') and '
           'not os.path.exists(\'src/api/ok.txt\') else 0)"' % log)
    return plan_text(parts=("api", "ui"), setup=cmd).replace(
        "Owns: src/api/", "Owns: src/api/, pyproject.toml", 1)


_CAUSE_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    os.makedirs(os.path.join(cwd, "src", pid), exist_ok=True)
    if pid == "api":
        if call == 1:
            open(os.path.join(cwd, "pyproject.toml"), "w").write("x\\n")
        else:
            open(os.path.join(cwd, "src", "api", "ok.txt"), "w").write("x")
    _done(cwd, pid)
    return 0, "wrote " + pid
'''


@nt_skip
def test_setup_recovers_without_manifest_edit(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    seen = []
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _CAUSE_CODER},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9),
        plan_txt=_cause_plan(log), events=lambda k, **f: seen.append((k, f)))
    assert run.build() == "ready"
    api = [f["failing"] for k, f in seen if k == "checks" and f["part"] == "api"]
    assert api[0] == ["setup"] and api[-1] == []


@nt_skip
def test_setup_retried_on_recheck_path_while_failed(tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9),
        plan_txt=_setup_plan(log))
    assert run.build() == "ready"
    n = _runs(log)
    run._maybe_setup("api", [])                      # nothing synced, no flag: no re-run
    assert _runs(log) == n
    run.parts["api"].setup_failed = "boom"
    run._maybe_setup("api", [])                      # the flag alone retries it
    assert _runs(log) == n + 1 and run.parts["api"].setup_failed == ""


_SLEEPING_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    (d / ("pid-" + pid)).write_text(str(os.getpid()))
    time.sleep(60.0)                                       # ended only by the stop
    return 0, "never reached"
'''


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                                   # a zombie is as good as dead
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@nt_skip
@pytest.mark.parametrize("roles_on", [True, False])
def test_budget_seconds_kills_inflight_and_stops(tmp_path, monkeypatch, roles_on):
    import time
    seen = []
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _SLEEPING_CODER},
        knobs=loop.Knobs(roles=roles_on, budget_seconds=3),
        events=lambda k, **f: seen.append((k, f)))
    t0 = time.time()
    assert run.build() == "budget seconds"
    assert time.time() - t0 < 30     # the sleeper runs 60s
    assert run.stop_reason == "budget seconds"
    assert [f for k, f in seen if k == "stop" and f["reason"] == "budget seconds"]
    pids = [int(p.read_text()) for p in fake.glob("pid-*")]
    assert pids, "no coder ever started"
    assert not [p for p in pids if _alive(p)]


@nt_skip
def test_budget_seconds_closes_claude_procs(tmp_path, monkeypatch):
    run, *_ = _make(tmp_path, monkeypatch, roles={"team-coder": _SLEEPING_CODER},
                    knobs=loop.Knobs(roles=True, budget_seconds=3))
    closed = []
    run._claude_procs.close = lambda: closed.append(1)
    assert run.build() == "budget seconds"
    assert closed


# ------------------------------------------------------- final-review fixes
@nt_skip
def test_roles_coder_prompt_carries_failing_checks_and_rule(tmp_path, monkeypatch):
    """C1: after a failing round the next coder turn is told which checks failed and
    why, plus the roles rule line."""
    run, root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done(2, 1)},
        knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9))
    assert run.build() == "ready"
    text = (root / "parts" / "api" / "turn-2.prompt.md").read_text()
    assert "Failing checks:" in text
    assert "api done" in text or "api" in text.split("Failing checks:")[1]
    assert "Other parts' files arrive when they go green" in text


@nt_skip
def test_after_recheck_on_already_reopened_part_counts_nothing(tmp_path, monkeypatch):
    """I2: a REQUEST reopened the part while its re-check ran: no second count and
    never a stop at the cap; the sync notes and failing output still ride along."""
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, reopen_cap=1))
    st = run.parts["api"] = loop.PartState("api", "/x/api", "base")
    st.state, st.ready, st.reopens = "open", False, 1      # the REQUEST reopen, at the cap
    st.failing, st.last_output = frozenset({"api-1"}), "boom"
    run._recheck_live.add("api")
    run._after_recheck("api", [("ui", ["src/ui/x.py"])], None)
    assert st.reopens == 1 and st.sync_reopens == 0
    assert not st.stopped and st.state == "open"
    assert st.sync_notes == [("ui", ["src/ui/x.py"])] and st.sync_failure == "boom"


@nt_skip
def test_held_request_at_reopen_cap_is_refused_and_part_goes_green(tmp_path, monkeypatch):
    """I6: with the cap spent, a REQUEST held while the audit ran is refused like the
    direct-request path at the cap: no reopen, the part goes green."""
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, reopen_cap=1))
    st = run.parts["api"] = loop.PartState("api", "/x/api", "base")
    st.state, st.reopens, st.round = "green-pending-audit", 1, 3
    req = ("ui", "src/api/a.py", "add X", "ui needs it")
    st.requests = [req]
    run.requests_log.append({"from_part": "ui", "to_part": "api", "path": req[1],
                             "change": req[2], "why": req[3],
                             "disposition": "delivered to an open owner"})
    greens = []
    monkeypatch.setattr(run, "_go_green", lambda pid, rnd: greens.append(pid))
    run._auditor_live.add("api")
    run._after_auditor("api", ("signoff", []), None)
    assert greens == ["api"] and st.reopens == 1 and st.state != "open"
    assert st.requests == []
    assert run.requests_log[0]["disposition"] == "owner was ready; reopen cap reached"


@nt_skip
def test_roles_mode_never_uses_live_tree_hand_over(tmp_path, monkeypatch):
    """I4: the green commit's sync is the only delivery in roles mode: no live-tree
    hand-over, so no duplicate "handed" listing next to the sync one."""
    from lib.team import gitops
    from test_team_loop import _make_ab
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
    called = []
    real = gitops.hand_over
    monkeypatch.setattr(gitops, "hand_over",
                        lambda *a, **k: (called.append(1), real(*a, **k))[1])
    run, root, _repo, _fake = _make_ab(
        tmp_path, monkeypatch, coder=coder,
        knobs=loop.Knobs(roles=True, seats=2, audit_cap=0, stuck_after=9))
    assert run.build() == "ready"
    assert called == [] and run.handovers == []
    b_prompts = "".join(p.read_text() for p in (root / "parts" / "b").glob("turn-*.prompt.md"))
    assert "The harness copied the current files of part" not in b_prompts
    assert "Part 'a' is green; the harness copied its files" in b_prompts
    assert not run.parts["b"].pending_from


@nt_skip
def test_push_green_git_failure_stops_the_part_not_the_run(tmp_path, monkeypatch):
    """M4: a git exception while pinning a green commit is that part's error stop."""
    from lib.team import sync
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0))
    real = sync.green_commit

    def boom(git, clone, base, plan, pid, idx):
        if pid == "api":
            raise RuntimeError("git exploded")
        return real(git, clone, base, plan, pid, idx)
    monkeypatch.setattr(sync, "green_commit", boom)
    assert run.build() == "error api"
    assert run.parts["api"].stopped == "error api" and not run.parts["api"].ready
    assert run.parts["ui"].ready


@nt_skip
def test_recheck_skipped_when_nothing_applied(tmp_path, monkeypatch):
    """M5: a re-check whose apply changed nothing (and no Setup failure) runs no checks."""
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0))
    assert run.build() == "ready"
    seen = []
    real = run.check_part
    run.check_part = lambda pid, count_round=True: (seen.append(pid), real(pid, count_round))[1]
    assert run.run_recheck("api") == []
    assert seen == []


@nt_skip
def test_coder_returning_after_run_stop_runs_no_checks_or_setup(tmp_path, monkeypatch):
    """M6: once the run has stopped (budget expiry), a coder that comes back is not
    checked and never marked green on stale results."""
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, roles={"team-coder": _coder_changes_done()},
        knobs=loop.Knobs(roles=True, audit_cap=0))
    real_turn, seen = run.coder_turn, []

    def turn(pid, *a, **k):
        out = real_turn(pid, *a, **k)
        run._set_stop("budget seconds")
        return out
    run.coder_turn = turn
    real_check = run.check_part
    run.check_part = lambda pid, count_round=True: (seen.append(pid), real_check(pid, count_round))[1]
    assert run.build() == "budget seconds"
    assert seen == []
    assert not any(st.ready for st in run.parts.values())


def test_reopen_cap_has_one_default():
    """M11: Knobs.reopen_cap takes its default from loop.REOPEN_CAP."""
    assert loop.Knobs().reopen_cap == loop.REOPEN_CAP == 2
