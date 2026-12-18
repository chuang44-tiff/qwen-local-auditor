"""Claude rescue (spec 5.6): one cloud call per stuck part once its debug episodes are
spent; guidance rides the coder's next prompt, RECUT stops the part, nothing of Qwen's
thinking reaches Claude, and an interrupt kills the Claude process. A fake `claude`
stands in; no real Claude is ever called."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time

import pytest

from lib.team import loop, plan, rescue
from test_team_debug import _CODER, _debugger, _PLAIN
from test_team_loop import _make

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

FAKE_CLAUDE = '''#!%s
import json, os, sys, time
d = os.environ["FAKE_CLAUDE_DIR"]
n = len([f for f in os.listdir(d) if f.startswith("stdin.")]) + 1
open(os.path.join(d, "stdin.%%d" %% n), "w").write(sys.stdin.read())
open(os.path.join(d, "pid.%%d" %% n), "w").write(str(os.getpid()))
if os.path.exists(os.path.join(d, "hang")):
    time.sleep(60)
gate = os.path.join(d, "gate")
if os.path.exists(gate):
    end = time.time() + 20
    while os.path.exists(gate) and time.time() < end:
        time.sleep(0.02)
reply = open(os.path.join(d, "reply.txt")).read()
print(json.dumps({"type": "result", "is_error": False, "result": reply,
                  "total_cost_usd": 0.01, "modelUsage": {"claude-test": {}}}))
''' % sys.executable


@pytest.fixture
def claude(tmp_path, monkeypatch):
    d = tmp_path / "claude-dir"
    d.mkdir()
    fake = tmp_path / "claude-bin"
    fake.write_text(FAKE_CLAUDE, encoding="utf-8")
    fake.chmod(0o755)
    if os.name == "nt":
        # Windows runs no script by its shebang; a .cmd is what which() finds there,
        # as it finds the real claude.cmd.
        shim = tmp_path / "claude-bin.cmd"
        shim.write_text('@"%s" "%s" %%*\r\n' % (sys.executable, fake), encoding="utf-8")
        fake = shim
    (d / "reply.txt").write_text("1. Make the api module export ALPHA.\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(d))
    monkeypatch.setenv("QWEN_ADVISOR_CLAUDE", str(fake))
    monkeypatch.setenv("QWEN_ADVISOR_TIMEOUT", "30")
    return d


def _inputs(d):
    return [(d / n).read_text() for n in sorted(os.listdir(d)) if n.startswith("stdin.")]


def _go(tmp_path, monkeypatch, debugger=_PLAIN, **kw):
    kw.setdefault("debug_episodes", 1)
    kw.setdefault("max_rounds", 12)
    kw.setdefault("rescue", "opus")
    return _make(tmp_path, monkeypatch,
                 roles={"team-coder": _CODER, "team-debugger": debugger},
                 knobs=loop.Knobs(roles=True, **kw))


# ------------------------------------------------------------------------ pure
def _part():
    return plan.parse_plan(
        "# Goal\nAdd.\n\n# Test command\npytest\n\n# Checklist\n"
        "- [ ] ok -- check: cmd pytest\n\n# Part: api\nOwns: src/api/\n\nDo the api.\n\n"
        "## Checks\n- [ ] api works -- check: cmd pytest\n")


def test_question_has_no_thinking():
    p = _part()
    q, ctx = rescue.question(
        p, p.parts[0], ["api.1"],
        "FAIL <thinking>SECRETOUT</thinking> assert 1 == 2\n<think>SECRETTHINK</think>tail",
        ["<thinking>SECRETDIAG</thinking> the code is wrong", "a peer lacks it\n</think>"],
        " src/api/a.py | 2 +-")
    blob = q + "\n" + ctx
    for bad in ("SECRETOUT", "SECRETTHINK", "SECRETDIAG", "<thinking>", "<think>", "</think>"):
        assert bad not in blob
    assert "assert 1 == 2" in ctx and "the code is wrong" in ctx
    assert "api.1" in ctx and "Add." in ctx and "src/api/a.py" in ctx
    assert "RECUT:" in q
    assert len(ctx) <= 12000


def test_question_caps_a_huge_output():
    p = _part()
    q, ctx = rescue.question(p, p.parts[0], ["api.1"], "x" * 50000, [], "")
    assert len(ctx) <= 12000


def test_secret_paths_leave_the_diff_stat():
    stat = rescue.safe_stat(" src/api/a.py | 2 +-\n .env | 1 +\n keys/id_rsa | 3 +++\n"
                            " 3 files changed")
    assert "a.py" in stat and ".env" not in stat and "id_rsa" not in stat


def test_parse_recut():
    kind, text = rescue.parse("ADVICE (claude-x, call 1 of 2):\nThe split is wrong.\n"
                              "RECUT: api and ui share one module\n")
    assert (kind, text) == ("recut", "api and ui share one module")


def test_parse_guidance():
    kind, text = rescue.parse("ADVICE (claude-x, call 1 of 2):\n1. Export ALPHA.\n"
                              "2. Run the api test.\n\nNot attached: x: not a file")
    assert kind == "guidance"
    assert text == "1. Export ALPHA.\n2. Run the api test."


def test_parse_empty_is_empty_guidance():
    assert rescue.parse("ADVICE (m, call 1 of 1):\n") == ("guidance", "")


# ------------------------------------------------------------------- loop wiring
def test_guidance_reaches_the_coder_and_one_rescue_per_part(tmp_path, monkeypatch, claude):
    run, root, _repo, fake = _go(tmp_path, monkeypatch)
    assert run.build() == "parts stopped"
    st = run.parts["api"]
    assert st.rescued and st.stopped == "debug episodes api"
    assert len(_inputs(claude)) == 1                    # one rescue per part
    assert run.parts["ui"].ready
    prompts = [p.read_text() for p in sorted(fake.glob("prompt-api-*"))]
    assert any("Export ALPHA" in t or "export ALPHA" in t for t in prompts)
    assert (root / "rescue-state" / "calls.jsonl").is_file()
    rec = json.loads((root / "rescue-state" / "calls.jsonl").read_text().splitlines()[0])
    assert rec["call"] == "rescue"


def test_recut_stops_part_only(tmp_path, monkeypatch, claude):
    (claude / "reply.txt").write_text("The parts overlap.\nRECUT: api and ui share a module\n")
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch)
    assert run.build() == "parts stopped"
    st = run.parts["api"]
    assert st.stopped == "re-cut needed: api and ui share a module"
    assert st.state == "stopped" and st.busy == ""
    assert run.parts["ui"].ready and not run.stop_reason


def test_rescue_off_by_default(tmp_path, monkeypatch, claude):
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch, rescue="")
    run.build()
    assert run.parts["api"].stopped == "debug episodes api"
    assert not run.parts["api"].rescued and _inputs(claude) == []


def test_run_wide_cap_zero_calls(tmp_path, monkeypatch, claude):
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch, rescue_cap=1)
    run._rescue_used = 1                                # the run's cap is already spent
    run.build()
    assert run.parts["api"].stopped == "debug episodes api" and _inputs(claude) == []


def test_unavailable_claude_stops_the_part(tmp_path, monkeypatch, claude):
    monkeypatch.setenv("QWEN_ADVISOR_CLAUDE", "/nonexistent/claude")
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch)
    assert run.build() == "parts stopped"
    st = run.parts["api"]
    assert st.stopped == "debug episodes api" and st.busy == ""


def test_rescue_uses_no_seat(tmp_path, monkeypatch, claude):
    (claude / "gate").write_text("x")
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch)
    seen = {}

    def watcher():
        end = time.time() + 40
        while time.time() < end and not (claude / "stdin.1").exists():
            time.sleep(0.02)
        seen["busy"] = run.parts["api"].busy
        seen["seats"] = run._seats_used()
        seen["coder"] = "api" in run._coder_live
        (claude / "gate").unlink()
    th = threading.Thread(target=watcher, daemon=True)
    th.start()
    run.build()
    th.join(5)
    assert seen == {"busy": "rescuing", "seats": 0, "coder": False}
    assert run.parts["api"].busy == ""


def test_no_qwen_thinking_reaches_claude(tmp_path, monkeypatch, claude):
    dbg = _debugger(
        "        return 0, ('DIAGNOSIS: <thinking>SECRETONE</thinking> the logic is wrong\\n'\n"
        "                   'CANDIDATES: none')\n",
        "        return 0, ('<think>SECRETTWO</think>a peer lacks the export')\n")
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch, dbg)
    run.build()
    sent = _inputs(claude)
    assert len(sent) == 1
    assert "the logic is wrong" in sent[0]
    for bad in ("SECRETONE", "SECRETTWO", "<thinking>", "<think>"):
        assert bad not in sent[0]


def test_interrupt_kills_rescue_process(tmp_path, monkeypatch, claude):
    (claude / "hang").write_text("x")
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch)
    seen = {}

    def stopper():
        end = time.time() + 40
        while time.time() < end and not (claude / "pid.1").exists():
            time.sleep(0.02)
        time.sleep(0.2)
        seen["pid"] = int((claude / "pid.1").read_text())
        run.interrupt()
    threading.Thread(target=stopper, daemon=True).start()
    t0 = time.time()
    assert run.build() == "interrupted"
    assert time.time() - t0 < 30
    assert run.parts["api"].busy == ""
    time.sleep(0.3)
    with pytest.raises(OSError):
        os.kill(seen["pid"], 0)


def test_proclist_kills_a_late_process(tmp_path):
    import subprocess
    procs = rescue.ProcList()
    procs.close()
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         start_new_session=True)
    procs.append(p)
    assert p.wait(timeout=10) != 0


# ------------------------------------------------------------------- the launcher
_SH_PY = ('#!/usr/bin/env bash\n'
          '[ "${1:-}" = -c ] && exit 0\n'
          '{\n'
          '  for v in QWEN_CLAUDE_BIN QWEN_ADVISOR_CLAUDE QWEN_ADVISOR_TIMEOUT '
          'QWEN_CLAUDE_TOOLS QWEN_ADVISOR_TOOLS; do\n'
          '    printf "%s=%s\\n" "$v" "${!v-<unset>}"\n'
          '  done\n'
          '} > "$FAKE_RECORD"\n')


def test_team_block_exports_the_claude_config(tmp_path):
    from test_cli import posix, record
    from test_cli import run
    fakepy = tmp_path / "fakepy"
    fakepy.write_text(_SH_PY, encoding="utf-8", newline="\n")
    fakepy.chmod(0o755)
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_CLAUDE_BIN=/opt/claude\nQWEN_ADVISOR_TIMEOUT=45\n"
                   "QWEN_CLAUDE_TOOLS=0\n", encoding="utf-8", newline="\n")
    (tmp_path / "plan.md").write_text("# Goal\nx\n", encoding="utf-8")
    r = run(tmp_path, ["--team", "plan.md", "--roles", "--rescue", "opus"],
            extra={"QWEN_PYTHON": posix(fakepy), "QWEN_CONFIG": posix(cfg),
                   "QA_TEAM_AGENT_CMD": ""})
    assert r.returncode == 0, r.stdout + r.stderr
    _argv, env = record(tmp_path)
    assert env["QWEN_CLAUDE_BIN"] == "/opt/claude"
    assert env["QWEN_ADVISOR_CLAUDE"] == "/opt/claude"
    assert env["QWEN_ADVISOR_TIMEOUT"] == "45"
    assert env["QWEN_CLAUDE_TOOLS"] == "0"
    assert env["QWEN_ADVISOR_TOOLS"] == "<unset>"


def test_team_block_claude_vars_only_with_roles(tmp_path):
    """M3: a plain --team run neither validates nor exports the Claude variables."""
    from test_cli import posix, record
    from test_cli import run
    fakepy = tmp_path / "fakepy"
    fakepy.write_text(_SH_PY, encoding="utf-8", newline="\n")
    fakepy.chmod(0o755)
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_CLAUDE_BIN=/opt/claude\nQWEN_ADVISOR_TIMEOUT=abc\n",
                   encoding="utf-8", newline="\n")
    (tmp_path / "plan.md").write_text("# Goal\nx\n", encoding="utf-8")
    extra = {"QWEN_PYTHON": posix(fakepy), "QWEN_CONFIG": posix(cfg),
             "QA_TEAM_AGENT_CMD": ""}
    r = run(tmp_path, ["--team", "plan.md"], extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    _argv, env = record(tmp_path)
    assert env["QWEN_ADVISOR_CLAUDE"] == "<unset>"
    r = run(tmp_path, ["--team", "plan.md", "--roles"], extra=extra)
    assert r.returncode == 2 and "QWEN_ADVISOR_TIMEOUT" in r.stderr


def test_recut_reason_in_state_is_one_capped_line(tmp_path, monkeypatch, claude):
    """M8: the re-cut text reaches state.json as one line of at most 200 characters."""
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch)
    run.parts["api"] = loop.PartState("api", "/x/api", "base")
    run._after_rescue("api", ("recut", "word " * 300 + "\nsecond line"), None)
    stopped = run.parts["api"].stopped
    assert stopped.startswith("re-cut needed: ") and "\n" not in stopped
    assert len(stopped) <= len("re-cut needed: ") + 200
