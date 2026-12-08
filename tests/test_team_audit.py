"""The role team's auditor: the pure reply parser and prompt, the read-only argv, and
the loop's handling of its verdicts on the fake agent (findings reopen a part, the
audit cap accepts over audit, a held request reopens on sign-off, the auditor never
overlaps its part's coder)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys

import pytest

from lib.swarm_engine import fences
from lib.team import agents, audit, finish, loop
from team_fixtures import two_part_plan
from test_team_loop import _HEAD, _make, nt_skip

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


# ------------------------------------------------------------------------- parse
def test_parse_signoff():
    assert audit.parse("looks fine\n```\nAUDIT: SIGNOFF\n```\n") == ("signoff", [])


def test_parse_findings_numbered():
    text = ("notes\n```\nAUDIT: FINDINGS\n"
            "1. src/api/a.py:3 | hard-coded answer | games the check\n"
            "2) src/api/b.py:9 | bare except | hides errors\n```\n")
    verdict, findings = audit.parse(text)
    assert verdict == "findings"
    assert findings == ["src/api/a.py:3 | hard-coded answer | games the check",
                        "src/api/b.py:9 | bare except | hides errors"]


@pytest.mark.parametrize("text", [
    "", "AUDIT: SIGNOFF", "```\nsome other block\n```", "```\nAUDIT: MAYBE\n```",
    "```\nAUDIT: FINDINGS\nno numbered lines here\n```", "```\nAUDIT: SIGNOFF"])
def test_parse_malformed_is_skipped(text):
    assert audit.parse(text) == ("skipped", [])


def test_parse_scrubs_thinking():
    text = ("<thinking>```\nAUDIT: SIGNOFF\n```</thinking>\n```\nAUDIT: FINDINGS\n"
            "1. a.py:1 | bad | because\n```\n")
    assert audit.parse(text) == ("findings", ["a.py:1 | bad | because"])
    assert audit.parse("<thinking>```\nAUDIT: SIGNOFF\n```") == ("skipped", [])


def test_prompt_carries_the_inputs():
    plan = two_part_plan()
    text = audit.prompt(plan, plan.parts[0], "+ALPHA = 2\n", "api.1: PASS ok",
                        ["api.j1"])
    for needle in (plan.goal, plan.parts[0].description, plan.parts[0].checks[0].text,
                   "+ALPHA = 2", "api.1: PASS ok", "api.j1", "AUDIT: SIGNOFF",
                   "AUDIT: FINDINGS"):
        assert needle in text


# -------------------------------------------------------------------------- argv
@pytest.mark.skipif(os.name == "nt", reason="--team builds on Linux and macOS only")
def test_auditor_argv_is_read_only(tmp_path):
    L = agents.Launcher([sys.executable, "-c", "pass"], str(tmp_path / "root"),
                        str(tmp_path / "repo"), 600, 900)
    part = two_part_plan().parts[0]
    clone = str(tmp_path / "clone")
    argv = L.auditor_argv(part, clone, "the prompt", None)
    assert "--confined" in argv
    assert argv[argv.index("--toolset") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("-t") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("--role-file") + 1] == os.path.join(L.roles_dir,
                                                               "team-auditor.md")
    assert argv[argv.index("-C") + 1] == clone
    assert argv[argv.index("--settings-extra") + 1] == L.settings_path
    assert argv[-2:] == ["-f", "the prompt"]
    assert L.auditor_argv(part, clone, "p", "sid-1")[-2:] == ["--resume", "sid-1"]
    assert os.path.isfile(os.path.join(L.roles_dir, "team-auditor.md"))
    assert fences.READ_TOOLS == "Read,Glob,Grep"


# ------------------------------------------------------------------- loop wiring
_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    _conc(d, pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    if call >= {{NEED}}:
        _done(cwd, pid)
    with open(d / ("prompt-%s-%d" % (pid, call)), "w") as fh:
        fh.write(prompt)
    _release(d, pid)
    return 0, "wrote " + pid
'''

_FINDINGS = ("```\\nAUDIT: FINDINGS\\n1. src/api/log.txt:1 | hard-coded | games the "
             "check\\n```")


def _coder(need=1):
    return _CODER.replace("{{NEED}}", str(need))


def _auditor(body):
    return _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    n = _calls(d, "audit-calls-" + pid)
    live = (d / ("coder-live-" + pid)).exists()
    with open(d / "audit_overlap", "a") as fh:
        fh.write(pid + " " + str(int(live)) + "\\n")
''' + body


_ALWAYS_FINDINGS = _auditor('''    return 0, "%s"
''' % _FINDINGS)
_SIGNOFF = _auditor('''    return 0, "```\\\\nAUDIT: SIGNOFF\\\\n```"
''')


def _knobs(**kw):
    return loop.Knobs(roles=True, **kw)


@nt_skip
def test_audit_cap_accepts_over_audit(tmp_path, monkeypatch):
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=2, max_rounds=8),
        roles={"team-coder": _coder(1), "team-auditor": _ALWAYS_FINDINGS})
    assert run.build() == "ready"
    st = run.parts["api"]
    assert st.ready and st.state == "green"
    assert st.audit_rejections == 2
    assert (fake / "audit-calls-api").read_text() == "3"       # 2 rejections + the accept
    assert [a["part"] for a in run.accepted_over_audit].count("api") == 1
    acc = [a for a in run.accepted_over_audit if a["part"] == "api"][0]
    assert acc["findings"] == ["src/api/log.txt:1 | hard-coded | games the check"]
    # the findings reached the coder's next prompt
    assert "hard-coded" in (fake / "prompt-api-2").read_text()


@nt_skip
def test_failing_round_does_not_reset_rejections(tmp_path, monkeypatch):
    # round 1 passes -> findings; round 2 fails its checks; round 3 passes
    coder = _CODER.replace(
        "if call >= {{NEED}}:",
        "if call == 2:\n        os.remove(os.path.join(cwd, 'src', pid, 'done.txt'))\n"
        "    if call in (1, 3):")
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=2, max_rounds=8, stuck_after=9),
        roles={"team-coder": coder, "team-auditor": _ALWAYS_FINDINGS})
    seen = []

    def watch(pid, count_round=True, _real=None):
        out = _real(pid, count_round=count_round)
        if pid == "api" and run.parts["api"].failing:
            seen.append(run.parts["api"].audit_rejections)
        return out
    real = run.check_part
    run.check_part = lambda pid, count_round=True: watch(pid, count_round, _real=real)
    assert run.build() == "ready"
    assert seen, "a failing round was expected"
    assert seen[0] == 1                       # still 1 rejection across the failing round
    assert run.parts["api"].audit_rejections == 2
    assert (fake / "audit-calls-api").read_text() == "3"


@nt_skip
def test_signoff_with_held_request_reopens(tmp_path, monkeypatch):
    fired = []

    def events(kind, **fields):
        if kind == "checks" and fields.get("part") == "api" and not fired:
            fired.append(1)                  # a peer's REQUEST lands on the owner
            run.parts["api"].requests.append(
                ("ui", "src/api/a.py", "export BETA", "ui needs it"))
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(), events=events,
        roles={"team-coder": _coder(1), "team-auditor": _SIGNOFF})
    assert run.build() == "ready"
    assert run.parts["api"].ready
    assert (fake / "audit-calls-api").read_text() == "2"      # audited again after
    assert "export BETA" in (fake / "prompt-api-2").read_text()
    assert run.parts["api"].requests == []


@nt_skip
def test_audit_cap_zero_skips_auditor(tmp_path, monkeypatch):
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=0),
        roles={"team-coder": _coder(1), "team-auditor": _ALWAYS_FINDINGS})
    assert run.build() == "ready"
    assert not (fake / "audit-calls-api").exists()
    assert not (fake / "audit-calls-ui").exists()


@nt_skip
def test_auditor_never_overlaps_coder(tmp_path, monkeypatch):
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=2),
        roles={"team-coder": _coder(2), "team-auditor": _ALWAYS_FINDINGS})
    assert run.build() == "ready"
    lines = (fake / "audit_overlap").read_text().split()
    assert lines and set(lines[1::2]) == {"0"}


@nt_skip
def test_auditor_skipped_on_malformed_reply_goes_green(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(),
        roles={"team-coder": _coder(1),
               "team-auditor": _auditor('    return 0, "no block here"\n')})
    assert run.build() == "ready"
    assert not run.accepted_over_audit
    assert {a["verdict"] for a in run.audits} == {"skipped"}


# -------------------------------------------------------- state.json and the report
ROLE_STATE_KEYS = {"state", "busy", "state_history", "green_commit", "audits",
                   "audit_rejections", "accepted_over_audit", "episodes", "reopens",
                   "syncs_in", "syncs_out", "sync_reopens", "setup_failed",
                   "rescued", "rescue"}


def _state(root):
    return json.loads((pathlib.Path(root) / "state.json").read_text(encoding="utf-8"))


@nt_skip
def test_state_json_roles_fields_only_in_roles(tmp_path, monkeypatch):
    run, root, _repo, _fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=2, max_rounds=8),
        roles={"team-coder": _coder(1), "team-auditor": _ALWAYS_FINDINGS})
    assert run.build() == "ready"
    data = _state(root)
    api = data["parts"]["api"]
    assert ROLE_STATE_KEYS <= set(api)
    assert api["state"] == "green" and api["busy"] == ""
    assert api["state_history"][0] == "open" and api["state_history"][-1] == "green"
    assert "green-pending-audit" in api["state_history"]
    assert api["audits"] == [{"round": 1, "verdict": "findings", "n_findings": 1},
                             {"round": 2, "verdict": "findings", "n_findings": 1},
                             {"round": 3, "verdict": "findings", "n_findings": 1}]
    assert api["audit_rejections"] == 2 and api["accepted_over_audit"] == 1
    assert api["green_commit"] and api["rescued"] is False
    assert data["audits"] >= 3 and data["accepted_over_audit"] >= 1
    assert data["stop"] == ""
    # no finding text, diagnosis or thinking reaches state.json
    assert "hard-coded" not in json.dumps(data)

    # without --roles the same file carries none of it
    plain, proot, _r, _f = _make(
        tmp_path, monkeypatch, tag="plain", knobs=loop.Knobs(),
        roles={"team-coder": _coder(1)})
    plain.build()
    pdata = _state(proot)
    assert not (ROLE_STATE_KEYS & set(pdata["parts"]["api"]))
    assert not ({"audits", "accepted_over_audit", "debug_runs", "rescues"} & set(pdata))


_SKIPPED = _auditor('''    return 0, "not a verdict"
''')


@nt_skip
def test_state_json_audit_skipped_is_distinct(tmp_path, monkeypatch):
    run, root, _repo, _fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(),
        roles={"team-coder": _coder(1), "team-auditor": _SKIPPED})
    assert run.build() == "ready"
    api = _state(root)["parts"]["api"]
    assert [a["verdict"] for a in api["audits"]] == ["audit-skipped"]
    assert api["accepted_over_audit"] == 0


@nt_skip
def test_report_roles_section(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(audit_cap=2, max_rounds=8),
        roles={"team-coder": _coder(1), "team-auditor": _ALWAYS_FINDINGS})
    result = run.build()
    # a part-local stop and a rescue, as the later turns of a longer run would leave them
    run.parts["ui"].stopped = "reopen cap ui"
    run.rescue_runs.append({"part": "ui", "kind": "recut",
                            "text": "<thinking>hid</thinking> split the part"})
    run.debug_runs.append({"part": "ui", "n": 1, "admissions": [], "diagnoses": [],
                           "failing": ["ui.1"], "fixed": True})
    outcome, _ref, report = finish.finish(run, result, finish.Manifest(str(run.root)))
    text = pathlib.Path(report).read_text(encoding="utf-8")
    at = text.index("## Roles")
    section = text[at:text.index("\n## ", at + 5)]
    assert "- api: green; history: open > green-pending-audit" in section
    assert "audits: 3 (signoff 0, findings 2, accepted over audit 1, skipped 0)" in section
    assert "accepted over audit (round 3): src/api/log.txt:1 | hard-coded" in section
    assert "- ui: " in section and "stopped: reopen cap ui" in section
    assert "debugger episodes: 1" in section and "the next round fixed the checks" in section
    assert "rescue: recut" in section
    assert "syncs:" in section
    assert "hid" not in text and "<thinking>" not in text


@nt_skip
def test_report_has_no_roles_section_without_roles(tmp_path, monkeypatch):
    run, _root, _repo, _fake = _make(
        tmp_path, monkeypatch, tag="plain", knobs=loop.Knobs(),
        roles={"team-coder": _coder(1)})
    result = run.build()
    _o, _ref, report = finish.finish(run, result, finish.Manifest(str(run.root)))
    assert "## Roles" not in pathlib.Path(report).read_text(encoding="utf-8")


@nt_skip
def test_dead_auditor_session_retried_fresh(tmp_path, monkeypatch):
    """I3: a resume that fails (rc 2) retires the auditor session and retries once
    fresh; the retry's verdict stands."""
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, knobs=_knobs(),
        roles={"team-coder": _coder(1), "team-auditor": _SIGNOFF})
    marked, seen, real_run, real_resume = [], [], run.launcher.run, run.sessions.resume_id
    run.sessions.resume_id = (lambda role, pid, cwd:
                              "dead-sid" if role == "auditor" else real_resume(role, pid, cwd))
    real_mark = run.sessions.mark_failed
    run.sessions.mark_failed = lambda role, pid: (marked.append((role, pid)),
                                                  real_mark(role, pid))

    def launch(name, argv, env):
        turn = real_run(name, argv, env)
        if name == "api-auditor":
            seen.append("--resume" in argv)
        if "--resume" in argv and name.endswith("-auditor"):
            turn.rc = 2
        return turn
    run.launcher.run = launch
    assert run.build() == "ready"
    assert ("auditor", "api") in marked
    assert seen == [True, False]               # the dead resume, then one fresh retry


def test_audit_parse_drops_unclosed_reasoning():
    """M1: a reasoning span that never closes cannot smuggle a verdict in."""
    assert audit.parse("<think>```\nAUDIT: SIGNOFF\n```") == ("skipped", [])
    assert audit.parse("reasoning</think>```\nAUDIT: SIGNOFF\n```") == ("signoff", [])
