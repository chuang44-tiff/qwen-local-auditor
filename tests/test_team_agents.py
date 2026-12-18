"""The build team's agent layer: coder/judge/planner argv and env, the deny block and
the owned grants, one turn's record parsed, session reuse keyed by role and part, the
group stop, and the prompt protocol -- the last one driven end to end against the
swarm's fake agent."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from lib.swarm_engine import fences
from lib.team import agents, prompts
from swarm_fixtures import FAKE
from team_fixtures import fake_env, tiny_repo, two_part_plan

needs_posix = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")
needs_symlink = pytest.mark.skipif(os.name == "nt", reason="file symlinks are the point")


def _launcher(tmp_path, agent_cmd=None):
    return agents.Launcher(agent_cmd or [sys.executable, "-c", "pass"],
                           str(tmp_path / "root"), str(tmp_path / "user-repo"),
                           600, 900)


def _turn(session, rc=0):
    return agents.Turn(rc, session, "", 0, 0, 0, [], rc == 5)


# ------------------------------------------------------------------------------- argv
def test_coder_argv_shape(tmp_path):
    L = _launcher(tmp_path)
    part = two_part_plan().parts[0]
    clone = str(tmp_path / "clone")
    argv = L.coder_argv(part, clone, "the prompt", None)
    assert "--confined" in argv
    assert "--resume" not in argv
    assert "-r" not in argv and "--test" not in argv
    grants = argv[argv.index("-t") + 1]
    assert grants.endswith(",Bash(qwen-test:*)")
    assert argv[len(L.agent_cmd):] == [
        "--json", "-q", "--warn-denials", "--shallow", "--confined",
        "--role-file", os.path.join(L.roles_dir, "team-coder.md"),
        "--toolset", "Read,Edit,Write,Glob,Grep,Bash",
        "--permission-mode", "dontAsk", "--plan", "off", "--advisor", "off",
        "--rescue", "off", "--timeout", "600", "-t",
        fences.owned_grants(clone, part.owns) + ",Bash(qwen-test:*)",
        "--settings-extra", L.settings_path, "-C", clone, "-f", "the prompt"]
    if os.name == "posix":                  # Windows modes carry no group/other bits
        assert os.stat(L.settings_path).st_mode & 0o777 == 0o600
    resumed = L.coder_argv(part, clone, "the prompt", "sid-9")
    assert resumed[-2:] == ["--resume", "sid-9"]
    assert "--resume" not in L.coder_argv(part, clone, "the prompt", "")


def test_judge_argv_has_cand_dir_and_no_bash(tmp_path):
    L = _launcher(tmp_path)
    part = two_part_plan().parts[0]
    cand = str(tmp_path / "cand")
    argv = L.judge_argv(part, str(tmp_path / "clone"), cand, "the prompt", None)
    assert argv[argv.index("-D") + 1] == cand
    assert argv[-2:] == ["-D", cand]           # the candidate dir comes after -f
    assert argv.index("-D") > argv.index("-f")
    assert "Bash" not in argv[argv.index("--toolset") + 1]
    assert "Bash" not in argv[argv.index("-t") + 1]
    assert argv[argv.index("-t") + 1] == "Read,Glob,Grep,Edit(%s/**)" % fences.rule_path(cand)
    # a resumed judge turn: -D still sits right after -f, --resume comes last
    resumed = L.judge_argv(part, str(tmp_path / "clone"), cand, "the prompt", "sid-4")
    i_f = resumed.index("-f")
    assert resumed[i_f:i_f + 4] == ["-f", "the prompt", "-D", cand]
    assert resumed[-2:] == ["--resume", "sid-4"]


def test_planner_argv_read_only(tmp_path):
    L = _launcher(tmp_path)
    argv = L.planner_argv(str(tmp_path / "repo"), "the prompt")
    assert argv[argv.index("--toolset") + 1] == "Read,Glob,Grep"
    assert "--confined" not in argv
    assert "-t" not in argv
    assert "--settings-extra" not in argv
    assert argv[-2:] == ["-f", "the prompt"]
    assert argv[argv.index("-C") + 1] == str(tmp_path / "repo")


# ------------------------------------------------------------------------------ grants
def test_owned_grants_spelling(tmp_path):
    clone = tmp_path / "clone"
    (clone / "src").mkdir(parents=True)
    (clone / "a.py").write_text("A = 1\n", encoding="utf-8")
    R = fences.rule_path(str(clone))
    grants = fences.owned_grants(str(clone), ("a.py", "src/")).split(",")
    assert grants[:3] == ["Read", "Glob", "Grep"]
    assert "Edit(%s/a.py)" % R in grants
    assert "Edit(%s/src/**)" % R in grants
    # an existing directory spells as a directory even without the trailing slash
    assert "Edit(%s/src/**)" % R in fences.owned_grants(str(clone), ("src",)).split(",")
    if os.name != "nt":
        link = tmp_path / "link"
        os.symlink(str(clone), str(link))
        through = fences.owned_grants(str(link), ("a.py", "src/")).split(",")
        assert "Edit(%s/a.py)" % R in through and "Edit(%s/src/**)" % R in through


def test_team_deny_settings_rules(tmp_path):
    root, user = tmp_path / "team root", tmp_path / "user repo"
    deny = fences.team_deny_settings(str(root), str(user))["permissions"]["deny"]
    # a space inside the path survives into every rule naming it
    assert all(" " in r for r in deny)
    R = fences.rule_path(str(root))
    for name in ("agents", "asks", "parts"):
        assert "Edit(%s/%s/**)" % (R, name) in deny
        assert "Read(%s/%s/**)" % (R, name) in deny
    assert "Edit(%s/state.json)" % R in deny
    assert "Edit(%s/plan.md)" % R in deny
    assert "Edit(%s/**)" % fences.rule_path(str(user)) in deny
    # nothing under root exists yet: the rules are listed all the same
    assert len(deny) == 9


def test_child_env_pins(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_INBOX", "/stray/inbox")
    monkeypatch.setenv("QWEN_INBOX_DEFER", "1")
    monkeypatch.setenv("QWEN_MSG_DIR", "/stray/msg")
    L = _launcher(tmp_path)
    env = L.child_env("api", "python3 -m pytest -q")
    assert env["QA_TEAM_CHILD"] == "1"
    assert env["QA_SUPERVISED"] == "1"
    assert env["QWEN_DEPTH"] == "shallow"
    assert env["QA_PIN_TEST_CMD"] == "python3 -m pytest -q"
    assert env["QWEN_TEST_WORKTREES"] == os.path.join(str(tmp_path / "root"), "tmp")
    assert env["QA_PIN_TEST_WORKTREES"] == env["QWEN_TEST_WORKTREES"]
    assert "QWEN_INBOX" not in env and "QWEN_INBOX_DEFER" not in env
    assert not [k for k in env if k.startswith("QWEN_MSG_")]
    env2 = L.child_env("api", "python3 -m pytest -q", inbox=str(tmp_path / "inbox"),
                       msg_env={"QWEN_MSG_SELF": "run/api"})
    assert env2["QWEN_INBOX"] == str(tmp_path / "inbox")
    assert env2["QWEN_MSG_SELF"] == "run/api"


# ---------------------------------------------------------------------- turn parsing
def test_parse_turn_timeout_no_stdout():
    turn = agents.parse_turn(5, "")
    assert turn.rc == 5 and turn.timed_out is True and turn.session == ""
    assert (turn.tokens_in, turn.tokens_out, turn.cache_read, turn.denied) == (0, 0, 0, [])
    other = agents.parse_turn(3, "no json here")
    assert other.rc == 3 and other.timed_out is False and other.session == ""
    assert (other.tokens_in, other.tokens_out, other.cache_read, other.denied) == (0, 0, 0, [])


def test_parse_turn_tokens_and_cache():
    rec = {"type": "result", "result": "done", "session_id": "sess-7",
           "usage": {"input_tokens": 100, "cache_creation_input_tokens": 20,
                     "cache_read_input_tokens": 500, "output_tokens": 10},
           "permission_denials": [{"tool_name": "WebFetch"}, {"tool_name": "Write"}]}
    turn = agents.parse_turn(0, "chatter on its own line\n" + json.dumps(rec))
    assert (turn.rc, turn.session, turn.result) == (0, "sess-7", "done")
    assert turn.tokens_in == 120 and turn.cache_read == 500 and turn.tokens_out == 10
    assert turn.denied == ["WebFetch", "Write"]
    assert turn.timed_out is False
    bare = agents.parse_turn(0, json.dumps({"session_id": "s", "result": "x"}))
    assert bare.tokens_in == 0 and bare.cache_read == 0 and bare.denied == []


_PRETTY_REC = {"type": "result", "result": "done", "session_id": "s1",
               "usage": {"input_tokens": 7, "cache_creation_input_tokens": 3,
                         "cache_read_input_tokens": 50, "output_tokens": 5}}


def _assert_record_turn(turn):
    assert (turn.session, turn.result) == ("s1", "done")
    assert (turn.tokens_in, turn.tokens_out, turn.cache_read) == (10, 5, 50)
    assert turn.denied == [] and turn.timed_out is False


def test_parse_turn_pretty_printed_record():
    # the shape the real qwen-agent --json prints: one object over many lines
    # (indent 2), possibly after a `watch: <url>` line
    stdout = "watch: http://x/#abc\n" + json.dumps(_PRETTY_REC, indent=2) + "\n"
    _assert_record_turn(agents.parse_turn(0, stdout))


def test_parse_turn_whole_text_record():
    _assert_record_turn(agents.parse_turn(0, json.dumps(_PRETTY_REC, indent=2)))


def test_parse_turn_single_line_still_works():
    stdout = "watch: http://x/#abc\n" + json.dumps(_PRETTY_REC) + "\n"
    _assert_record_turn(agents.parse_turn(0, stdout))


def test_edge_parse_turn_pretty_shapes():
    # rc 5 with a pretty record is not the timeout shape: the agent printed its
    # record before its own timeout ended it
    t5 = agents.parse_turn(5, "watch: http://x/#abc\n" + json.dumps(_PRETTY_REC, indent=2))
    assert t5.timed_out is False and t5.session == "s1" and t5.tokens_in == 10
    # rc 5 with pretty GARBAGE (a `{` at column 0 that opens nothing parseable) is
    # the timeout shape, and so is any rc with nothing to parse at all
    junk = "watch: http://x\n{\n not json at all\n}\n"
    t5j = agents.parse_turn(5, junk)
    assert t5j.timed_out is True and t5j.session == ""
    assert agents.parse_turn(0, junk).session == ""
    # a pretty record followed by a line of its own: the tail from the LAST `{`
    # column-0 line to the end does not parse, and no single line does either --
    # the empty Turn, never a guess (the per-line scan cannot reassemble it)
    after = agents.parse_turn(0, json.dumps(_PRETTY_REC, indent=2) + "\ntrailer\n")
    assert after.session == "" and after.tokens_in == 0
    # two pretty objects in sequence: the LAST { at column 0 opens the record
    two = (json.dumps({"session_id": "junk"}, indent=2) + "\n"
           + json.dumps(_PRETTY_REC, indent=2))
    _assert_record_turn(agents.parse_turn(0, two))
    # CRLF lines: the record still opens at column 0 and parses (the \r is JSON
    # whitespace between tokens)
    crlf = ("watch: http://x\r\n"
            + json.dumps(_PRETTY_REC, indent=2).replace("\n", "\r\n") + "\r\n")
    _assert_record_turn(agents.parse_turn(0, crlf))
    # a child whose pipes gave nothing at all
    assert agents.parse_turn(5, None).timed_out is True
    assert agents.parse_turn(0, None).session == ""
    # whitespace-only stdout is as empty as empty stdout
    assert agents.parse_turn(5, "  \n\t").timed_out is True
    assert agents.parse_turn(0, " \n").session == ""
    # a child killed mid-print: a truncated pretty record is nothing to parse,
    # so rc 5 is the timeout shape (no session, Sessions stays unpoisoned)
    half = 'watch: http://x\n{\n  "session_id": "s1",\n  "resu'
    t_half = agents.parse_turn(5, half)
    assert t_half.timed_out is True and t_half.session == ""
    # a stray `{` line AFTER a single-line record: the tail from the last column-0
    # `{` to the end is just "{\n" -- unparseable -- and the per-line scan still
    # finds the record
    _assert_record_turn(agents.parse_turn(0, json.dumps(_PRETTY_REC) + "\n{\n"))


# ---------------------------------------------------------------------- sessions
def test_sessions_reuse_rules(tmp_path):
    cwd = str(tmp_path / "clone")
    s = agents.Sessions(reuse=True, ceiling=50000)
    assert s.resume_id("coder", "api", cwd) is None
    assert s.fresh_reason("coder", "api") == "first"
    s.record("coder", "api", _turn("sid-1"))
    assert s.resume_id("coder", "api", cwd) == "sid-1"
    off = agents.Sessions(reuse=False, ceiling=50000)
    off.record("coder", "api", _turn("sid-1"))
    assert off.resume_id("coder", "api", cwd) is None
    assert off.fresh_reason("coder", "api") == "reuse off"
    at_ceiling = agents.Sessions(True, 50000, context_of=lambda cwd_, sid: 50000)
    at_ceiling.record("coder", "api", _turn("sid-1"))
    assert at_ceiling.resume_id("coder", "api", cwd) is None
    assert at_ceiling.fresh_reason("coder", "api") == "ceiling"
    unknown_ctx = agents.Sessions(True, 50000, context_of=lambda cwd_, sid: None)
    unknown_ctx.record("coder", "api", _turn("sid-1"))
    assert unknown_ctx.resume_id("coder", "api", cwd) == "sid-1"   # None reads as small
    s.mark_failed("coder", "api")
    assert s.resume_id("coder", "api", cwd) is None
    assert s.fresh_reason("coder", "api") == "resume failed"
    s.record("coder", "api", _turn("sid-2"))                       # fresh work again
    assert s.resume_id("coder", "api", cwd) == "sid-2"


def test_sessions_never_cross_roles(tmp_path):
    cwd = str(tmp_path / "clone")
    s = agents.Sessions(True, 50000)
    s.record("coder", "api", _turn("sid-coder"))
    assert s.resume_id("judge", "api", cwd) is None
    assert s.fresh_reason("judge", "api") == "first"
    assert s.resume_id("coder", "api", cwd) == "sid-coder"
    s.record("judge", "ui", _turn("sid-judge"))
    assert s.resume_id("coder", "ui", cwd) is None     # parts do not cross either
    assert s.resume_id("judge", "ui", cwd) == "sid-judge"


def test_sessions_keep_sid_on_timeout(tmp_path):
    cwd = str(tmp_path / "clone")
    s = agents.Sessions(True, 50000)
    s.record("coder", "api", _turn("sid-1"))
    s.record("coder", "api", _turn("", rc=5))          # a timeout names no session
    assert s.resume_id("coder", "api", cwd) == "sid-1"


# ---------------------------------------------------------------------- launch/stop
GRANDCHILD = """
import os, sys, time
with open(sys.argv[1] + ".tmp", "w") as fh:    # atomic: the test reads it on sight
    fh.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(60)
"""

SPAWNER = """
import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]])
time.sleep(60)
"""


def _pid_gone(pid):
    """True once the process is gone. Not os.kill(pid, 0) on Windows: that call
    TERMINATES the process there, and the test would kill what it means to check."""
    if os.name == "nt":
        from lib.swarm_engine.runlock import pid_alive
        return not pid_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    return False


def test_run_and_stop_all_kill_group(tmp_path, monkeypatch):
    # POSIX: SIGTERM then SIGKILL to the session's group; Windows: taskkill /T after
    # WINDOWS_STOP_GRACE. Either way the grandchild the agent spawned must die too.
    grand = tmp_path / "grandchild.py"
    grand.write_text(GRANDCHILD, encoding="utf-8")
    spawn = tmp_path / "spawner.py"
    spawn.write_text(SPAWNER, encoding="utf-8")
    pidfile = tmp_path / "grandchild.pid"
    monkeypatch.setattr(agents, "STOP_GRACE", 1)
    monkeypatch.setattr(agents, "WINDOWS_STOP_GRACE", 1)
    L = _launcher(tmp_path)
    argv = [sys.executable, str(spawn), str(pidfile), str(grand)]
    seen = {}

    def go():
        seen["turn"] = L.run("api", argv, L.child_env("api", "python3 -m pytest -q"))

    th = threading.Thread(target=go)
    th.start()
    deadline = time.time() + 30
    while not pidfile.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert pidfile.exists(), "the grandchild never started"
    pid = int(pidfile.read_text())
    L.stop_all()
    th.join(timeout=30)
    assert not th.is_alive(), "run() never returned after the stop"
    assert seen["turn"].rc != 0
    deadline = time.time() + 5
    while time.time() < deadline and not _pid_gone(pid):
        time.sleep(0.05)
    assert _pid_gone(pid), "the grandchild outlived the stop"


STUBBORN_SPAWNER = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)     # a polite ask is refused
subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]])
time.sleep(60)
"""

STUBBORN_GRANDCHILD = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".tmp", "w") as fh:    # atomic: the test reads it on sight
    fh.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(60)
"""


@needs_posix
def test_edge_stop_all_kill_group_stubborn(tmp_path, monkeypatch):
    """SIGTERM-ignoring children must die to the STOP_GRACE escalation: the wait
    times out and _kill_group SIGKILLs the whole group. Killing on a plain SIGTERM
    (the other group test) never reaches this path."""
    grand = tmp_path / "stubborn_child.py"
    grand.write_text(STUBBORN_GRANDCHILD, encoding="utf-8")
    spawn = tmp_path / "stubborn.py"
    spawn.write_text(STUBBORN_SPAWNER, encoding="utf-8")
    pidfile = tmp_path / "stubborn.pid"
    monkeypatch.setattr(agents, "STOP_GRACE", 1)
    L = _launcher(tmp_path)
    argv = [sys.executable, str(spawn), str(pidfile), str(grand)]
    seen = {}

    def go():
        seen["turn"] = L.run("stub", argv, L.child_env("stub", "python3 -m pytest -q"))

    th = threading.Thread(target=go)
    th.start()
    deadline = time.time() + 30
    while not pidfile.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert pidfile.exists(), "the stubborn grandchild never started"
    pid = int(pidfile.read_text())
    began = time.time()
    L.stop_all()
    assert time.time() - began < 15.0, "stop_all hung instead of escalating after grace"
    th.join(timeout=30)
    assert not th.is_alive(), "run() never returned after the escalated stop"
    assert seen["turn"].rc != 0
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.05)
    with pytest.raises(OSError):
        os.kill(pid, 0)


CODER_WRITES = """
import os
def answer_cwd(prompt, resumed, cwd):
    with open(os.path.join(cwd, "src", "api", "new.py"), "w", encoding="utf-8") as fh:
        fh.write("NEW = 1\\n")
    return 0, "```json\\n{}\\n```"
"""


def test_runs_against_fake_swarm_agent(tmp_path):
    clone = tiny_repo(tmp_path / "clone")
    fake = fake_env(tmp_path, {"team-coder": CODER_WRITES})
    L = _launcher(tmp_path, agent_cmd=[sys.executable, str(FAKE)])
    plan = two_part_plan()
    prompt = prompts.write_prompt(str(tmp_path / "parts" / "api"), 1, "write the file")
    argv = L.coder_argv(plan.parts[0], str(clone), prompt, None)
    env = L.child_env("api", plan.test_cmd)
    env.update(fake)
    turn = L.run("api", argv, env)
    assert turn.rc == 0
    assert turn.session.startswith("sess-")
    assert (clone / "src" / "api" / "new.py").exists()
    assert turn.tokens_in == 100 and turn.tokens_out == 10


# ---------------------------------------------------------------------- prompts
def test_requests_and_quoting():
    result = ("I finished the part.\n"
              "REQUEST: src/ui/b.py | rename X to Y | the api name reads better\n"
              "REQUEST: src/ui/b.py | only two fields\n")
    assert prompts.parse_requests(result) == [
        ("src/ui/b.py", "rename X to Y", "the api name reads better")]
    # exactly three fields: a fourth pipe splits it into non-protocol prose
    assert prompts.parse_requests("REQUEST: a | b | c | d") == []
    # an empty field is not a request either
    assert prompts.parse_requests("REQUEST: a |  | c") == []
    plan = two_part_plan()
    text = prompts.coder_prompt(plan, plan.parts[0], first=False,
                                requests=[("api", "src/ui/b.py", "rename X to Y",
                                           "the api name reads better")])
    assert prompts.QUOTE_HEAD in text
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, re.S)
    assert any("rename X to Y" in b and "the api name reads better" in b for b in blocks)


def test_parse_diagnosis():
    text = ("The check fails because ALPHA is 1, not 2.\n\n"
            "CANDIDATES: tests/judge/api/test_api_j1.py\n"
            "junk after the list")
    assert prompts.parse_diagnosis(text) == "The check fails because ALPHA is 1, not 2."
    assert prompts.parse_diagnosis("no candidates line  \n") == "no candidates line"


# ---------------------------------------------------------------------- edge shapes
def test_edge_parse_turn_shapes():
    # the LAST line that parses as a JSON object is the record; arrays and junk go by
    turn = agents.parse_turn(0, '{"session_id": "first"}\n[1, 2]\nnot json\n'
                               + json.dumps({"session_id": "second", "result": "r"}))
    assert turn.session == "second" and turn.result == "r"
    # rc 5 WITH a parseable record is not the timeout shape -- it has a session
    t5 = agents.parse_turn(5, json.dumps({"session_id": "s", "result": "partial"}))
    assert t5.timed_out is False and t5.session == "s"
    # rc 5 with a top-level array is still nothing to parse: the timeout shape
    t5j = agents.parse_turn(5, "[1, 2]")
    assert t5j.timed_out is True and t5j.session == "" and t5j.rc == 5
    # usage values that are not numbers read as 0, never a crash
    weird = agents.parse_turn(0, json.dumps({"session_id": "s", "usage": "none"}))
    assert (weird.tokens_in, weird.tokens_out, weird.cache_read) == (0, 0, 0)


def test_edge_owned_grants_shapes(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    assert fences.owned_grants(str(clone), ()) == "Read,Glob,Grep"
    # a path that does not exist on disk yet is a file rule, not a directory rule
    R = fences.rule_path(str(clone))
    assert "Edit(%s/new/mod.py)" % R in fences.owned_grants(str(clone), ("new/mod.py",)).split(",")
    # a directory written with a backslash and a trailing one still reads as a dir
    (clone / "deep").mkdir()
    assert "Edit(%s/deep/**)" % R in fences.owned_grants(str(clone), ("deep\\",)).split(",")
    # a clone path with a space keeps its space inside the rule
    roomy = tmp_path / "my clone"
    roomy.mkdir()
    Rw = fences.rule_path(str(roomy))
    assert " " in Rw
    assert fences.owned_grants(str(roomy), ("a file.py",)) == "Read,Glob,Grep,Edit(%s/a file.py)" % Rw


def test_edge_run_after_stop_all(tmp_path):
    L = _launcher(tmp_path)
    L.stop_all()                      # nothing live yet: it answers, and it seals the launcher
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    turn = L.run("api", argv, L.child_env("api", "python3 -m pytest -q"))
    assert turn.rc == -1 and turn.session == "" and turn.timed_out is False


def test_edge_run_non_utf8_stdout(tmp_path):
    L = _launcher(tmp_path)
    argv = [sys.executable, "-c",
            "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe'); sys.stdout.flush()"]
    turn = L.run("api", argv, L.child_env("api", "python3 -m pytest -q"))
    assert turn.rc == 0               # bytes that decode to nothing readable
    assert turn.session == "" and not turn.timed_out


def test_edge_write_prompt(tmp_path):
    path = prompts.write_prompt(str(tmp_path / "no" / "such" / "dir"), 3, "the text")
    assert path == os.path.join(str(tmp_path / "no" / "such" / "dir"), "turn-3.prompt.md")
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "the text"


def test_edge_prompt_sections():
    plan = two_part_plan()
    part = plan.parts[0]
    first = prompts.coder_prompt(plan, part, first=True)
    for needle in (plan.goal, part.description, "src/api/", "Provides:",
                   "api.1", "all.1", "REQUEST: <path> | <change> | <why>"):
        assert needle in first
    assert "Consumes:" not in first                      # api only provides
    assert "Consumes:" in prompts.coder_prompt(plan, plan.parts[1], first=True)
    assert prompts.coder_prompt(plan, part, first=False).startswith("Continue")
    found = prompts.coder_prompt(plan, part, first=False,
                                 findings=[SimpleNamespace(kind="out_of_scope",
                                                           path="src/ui/x.py")])
    assert "- out_of_scope: src/ui/x.py" in found
    handoff = prompts.handoff_text(plan, part, "2 files changed", "", "the cause")
    assert "2 files changed" in handoff and "the cause" in handoff
    assert "Last failure" not in handoff
    jp = prompts.judge_prompt(plan, part, "FAILED tests/test_a.py\n", ["old cause"],
                              "tests/judge/api/")
    assert "tests/judge/api/" in jp and "CANDIDATES:" in jp and "old cause" in jp
    blocks = re.findall(r"```[^\n]*\n(.*?)```", jp, re.S)
    assert any("FAILED tests/test_a.py" in b for b in blocks)
