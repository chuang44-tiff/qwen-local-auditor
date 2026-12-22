"""lib/advisor_mcp.py: the advisor tool. A fake `claude` records what it was given; no
network, no real model. The fake is a POSIX script, so the exec tests skip on Windows
(the module itself is plain stdlib)."""
import io
import json
import os
import subprocess
import sys
import time

import pytest

LIB = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "skill", "local-auditor"))
sys.path.insert(0, LIB)
from lib import advisor_mcp as am  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake claude is a POSIX script")

# One ask() from a process of its own, for the budget's process-level half.
RUN_ASK = r'''import os, sys
sys.path.insert(0, os.environ["QA_LIB"])
from lib import advisor_mcp as am
try:
    print("OK " + am.ask(sys.argv[1], "", None, os.environ, os.getcwd()))
    sys.exit(0)
except Exception as e:
    print("%s: %s" % (type(e).__name__, e))
    sys.exit(3)
'''

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ["FAKE_ADV_DIR"]
n = len([f for f in os.listdir(d) if f.startswith("argv.")]) + 1
json.dump(sys.argv[1:], open(os.path.join(d, "argv.%d" % n), "w"))
json.dump(dict(os.environ), open(os.path.join(d, "env.%d" % n), "w"))
open(os.path.join(d, "stdin.%d" % n), "w").write(sys.stdin.read())
open(os.path.join(d, "cwd.%d" % n), "w").write(os.getcwd() + "\n" + "\n".join(os.listdir(".")))
mode = os.environ.get("FAKE_ADV_MODE", "ok")
if mode == "slow":
    time.sleep(5)
if mode == "junk":
    print("not json"); sys.exit(1)
if mode == "err":
    print(json.dumps({"type": "result", "is_error": True, "result": "usage limit reached"})); sys.exit(1)
print(json.dumps({"type": "result", "is_error": False, "result": "Take option A: the probe shows it.",
                  "total_cost_usd": 0.12, "modelUsage": {"claude-opus-test": {"outputTokens": 9}}}))
'''


@pytest.fixture
def adv(tmp_path):
    fake = tmp_path / "claude"
    fake.write_text(FAKE, encoding="utf-8")
    fake.chmod(0o755)
    calls = tmp_path / "calls"; calls.mkdir()
    state = tmp_path / "state"; state.mkdir()
    root = tmp_path / "root"; root.mkdir()
    (root / "a.py").write_text("print('a')\n", encoding="utf-8")
    env = dict(os.environ)
    env.update({"ANTHROPIC_BASE_URL": "http://127.0.0.1:8001", "ANTHROPIC_MODEL": "qwen",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "qwen", "ANTHROPIC_AUTH_TOKEN": "dummy",
                "CLAUDE_CODE_SUBAGENT_MODEL": "qwen", "CLAUDE_CODE_EFFORT_LEVEL": "xhigh",
                "CLAUDE_EFFORT": "xhigh", "AWS_BEARER_TOKEN_BEDROCK": "x",
                "QA_ADVISOR_MODEL": "opus", "QA_ADVISOR_STATE": str(state),
                "QA_ADVISOR_MAX_CALLS": "4", "QA_ADVISOR_TIMEOUT": "30",
                "QA_ADVISOR_LOG": str(tmp_path / "advisor.md"),
                "QA_ADVISOR_CLAUDE": str(fake), "FAKE_ADV_DIR": str(calls)})
    return {"env": env, "calls": calls, "state": state, "root": root, "tmp": tmp_path}


def records(state):
    p = state / "calls.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


@posix_only
def test_ok_call_returns_advice_and_logs(adv):
    out = am.ask("Keep claim F2?", "probe output: X", ["a.py"], adv["env"], str(adv["root"]))
    assert out.startswith("ADVICE (claude-opus-test, call 1 of 4):")
    assert "Take option A" in out
    argv = json.loads((adv["calls"] / "argv.1").read_text())
    assert argv == ["-p", "--model", "opus", "--tools", "", "--strict-mcp-config",
                    "--setting-sources", "", "--no-session-persistence",
                    "--output-format", "json", "--max-turns", "1"]
    assert "--effort" not in argv
    brief = (adv["calls"] / "stdin.1").read_text()
    assert "QUESTION: Keep claim F2?" in brief and "CONTEXT: probe output: X" in brief
    assert "FILE a.py" in brief and "print('a')" in brief
    cwd_lines = (adv["calls"] / "cwd.1").read_text().splitlines()
    assert cwd_lines[0] != str(adv["root"]) and cwd_lines[1:] == []      # an empty temp dir
    log = (adv["tmp"] / "advisor.md").read_text()
    assert "Keep claim F2?" in log and "Take option A" in log
    [rec] = records(adv["state"])
    assert (rec["n"], rec["model"], rec["cost_usd"], rec["unavailable"]) == (1, "claude-opus-test", 0.12, None)
    assert isinstance(rec["seconds"], float)
    assert rec["call"] == "ask" and "trigger" not in rec and "source" not in rec


@posix_only
def test_record_names_the_call_from_the_env(adv):
    for name, call in (("a", "rescue"), ("b", "plan")):
        state = adv["state"].parent / name
        state.mkdir()
        env = dict(adv["env"], QA_ADVISOR_STATE=str(state), QA_CLAUDE_CALL=call)
        am.ask("Q?", "C", None, env, str(adv["root"]))
        assert [r["call"] for r in records(state)] == [call]


@posix_only
def test_tools_mode_reads_the_root_read_only(adv):
    env = dict(adv["env"], QA_ADVISOR_TOOLS="1")
    am.ask("Is the plan right?", "", None, env, str(adv["root"]))
    argv = json.loads((adv["calls"] / "argv.1").read_text())
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--max-turns") + 1] == str(am.TOOL_TURNS)
    assert "--allowedTools" not in argv and "--dangerously-skip-permissions" not in argv
    cwd_lines = (adv["calls"] / "cwd.1").read_text().splitlines()
    assert cwd_lines[0] == os.path.realpath(adv["root"]) and "a.py" in cwd_lines[1:]
    assert (adv["root"] / "a.py").exists()                   # the root is never removed
    brief = (adv["calls"] / "stdin.1").read_text()
    assert "YOU CAN READ THE CODE" in brief and "You cannot run anything or see" not in brief
    [rec] = records(adv["state"])
    assert rec["tools"] is True


@posix_only
def test_tools_mode_is_off_unless_exactly_1(adv):
    am.ask("q", "", None, dict(adv["env"], QA_ADVISOR_TOOLS="yes"), str(adv["root"]))
    argv = json.loads((adv["calls"] / "argv.1").read_text())
    assert argv[argv.index("--tools") + 1] == "" and argv[-1] == "1"
    assert "YOU CAN READ THE CODE" not in (adv["calls"] / "stdin.1").read_text()
    assert records(adv["state"])[0]["tools"] is False


@posix_only
def test_child_env_has_no_qwen_redirect(adv):
    am.ask("q", "", None, adv["env"], str(adv["root"]))
    env = json.loads((adv["calls"] / "env.1").read_text())
    leaked = [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))
              or k in ("CLAUDE_EFFORT", "AWS_BEARER_TOKEN_BEDROCK")]
    assert leaked == []
    assert env["HOME"] == os.environ["HOME"]          # the login lives under HOME


@posix_only
def test_budget_is_shared_across_servers(adv):
    adv["env"]["QA_ADVISOR_MAX_CALLS"] = "2"
    am.ask("q1", "", None, adv["env"], str(adv["root"]))
    # a second server process of the same run: same state dir, fresh module state
    out = am.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                     "params": {"name": "ask", "arguments": {"question": "q2"}}},
                    env=adv["env"], root=str(adv["root"]))
    assert "call 2 of 2" in out["result"]["content"][0]["text"]
    with pytest.raises(am.Unavailable, match="budget of 2 advisor calls"):
        am.ask("q3", "", None, adv["env"], str(adv["root"]))
    assert len(list(adv["calls"].glob("argv.*"))) == 2        # the third never ran claude


def ask_in_process(adv, question):
    """One ask() run by a separate python process against adv's state dir: the only
    thing the two runs can share is that directory, which is the point."""
    runner = adv["tmp"] / "run-ask.py"
    runner.write_text(RUN_ASK, encoding="utf-8")
    p = subprocess.run([sys.executable, str(runner), question], env=dict(adv["env"], QA_LIB=LIB),
                       cwd=str(adv["root"]), capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout + p.stderr).strip()


@posix_only
def test_budget_is_shared_across_processes(adv):
    # The budget of a run is not per server process: --until-done gives every coder round
    # its own advisor server, all pointed at ONE state dir, so the cap has to survive the
    # process that made the first call.
    adv["env"]["QA_ADVISOR_MAX_CALLS"] = "1"
    rc, out = ask_in_process(adv, "q1")
    assert rc == 0 and out.startswith("OK ADVICE (") and "call 1 of 1" in out
    rc, out = ask_in_process(adv, "q2")
    assert rc == 3
    assert "Unavailable: the budget of 1 advisor calls for this run is spent" in out
    assert (adv["state"] / "count").read_text() == "1"       # the second call spent nothing
    assert len(records(adv["state"])) == 1                   # and never reached claude
    assert not list(adv["calls"].glob("argv.2"))


@posix_only
def test_refusals_spend_nothing(adv):
    with pytest.raises(am.Refused, match="question"):
        am.ask("  ", "", None, adv["env"], str(adv["root"]))
    with pytest.raises(am.Refused, match="12000"):
        am.ask("q", "x" * 12001, None, adv["env"], str(adv["root"]))
    with pytest.raises(am.Refused, match="at most 5"):
        am.ask("q", "", ["a.py"] * 6, adv["env"], str(adv["root"]))
    assert not (adv["state"] / "count").exists() or (adv["state"] / "count").read_text().strip() == "0"


@posix_only
def test_paths_outside_root_are_not_attached(adv):
    outside = adv["tmp"] / "secret.txt"; outside.write_text("SECRET", encoding="utf-8")
    os.symlink(str(outside), str(adv["root"] / "link.txt"))
    out = am.ask("q", "", ["../secret.txt", str(outside), "link.txt", "nope.py", "a.py"],
                 adv["env"], str(adv["root"]))
    brief = (adv["calls"] / "stdin.1").read_text()
    assert "SECRET" not in brief and "print('a')" in brief
    for p in ("../secret.txt", str(outside), "link.txt"):
        assert "%s: outside the working directory, not attached" % p in out
    assert "nope.py: not a file, not attached" in out


@posix_only
@pytest.mark.parametrize("mode,why", [("err", "claude reported an error: usage limit reached"),
                                      ("junk", "no readable answer"),
                                      ("slow", "no answer within 1s")])
def test_failures_are_unavailable_results(adv, mode, why):
    adv["env"]["FAKE_ADV_MODE"] = mode
    adv["env"]["QA_ADVISOR_TIMEOUT"] = "1"
    reply = am.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "ask", "arguments": {"question": "q"}}},
                      env=adv["env"], root=str(adv["root"]))
    text = reply["result"]["content"][0]["text"]
    assert text.startswith("ADVISOR UNAVAILABLE: ") and why in text
    assert text.endswith("Decide on the evidence you have.")
    assert reply["result"]["isError"] is False
    assert records(adv["state"])[-1]["unavailable"] is not None


def test_no_claude_and_no_state_are_unavailable(adv, tmp_path):
    env = dict(adv["env"], QA_ADVISOR_CLAUDE=str(tmp_path / "missing-claude"))
    with pytest.raises(am.Unavailable, match="could not start claude"):
        am.ask("q", "", None, env, str(adv["root"]))
    env = dict(adv["env"]); env.pop("QA_ADVISOR_STATE")
    with pytest.raises(am.Unavailable, match="state directory"):
        am.ask("q", "", None, env, str(adv["root"]))


def test_mcp_protocol(adv):
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}}]
    out = io.StringIO()
    am.serve(io.StringIO("\n".join(json.dumps(l) for l in lines) + "\nnot json\n"), out,
             env=adv["env"], root=str(adv["root"]))
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert replies[0]["result"]["serverInfo"]["name"] == "qla-advisor"
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["ask"]
    assert replies[2]["error"]["code"] == -32602
    assert replies[3]["error"]["code"] == -32700
    assert len(replies) == 4                      # the notification got no reply


@posix_only
def test_bare_claude_name_is_found_on_path(adv):
    env = dict(adv["env"], QA_ADVISOR_CLAUDE="claude",
               PATH=str(adv["tmp"]) + os.pathsep + adv["env"].get("PATH", ""))
    assert am.ask("q", "", None, env, str(adv["root"])).startswith("ADVICE (")


@posix_only
def test_unreadable_and_odd_paths_are_notes(adv):
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    f = adv["root"] / "locked.py"; f.write_text("x", encoding="utf-8"); f.chmod(0)
    try:
        out = am.ask("q", "", ["locked.py", "bad\x00name", "a.py"], adv["env"], str(adv["root"]))
    finally:
        f.chmod(0o644)
    assert "locked.py: unreadable, not attached" in out
    assert "not attached" in out.split("bad")[1]
    assert "print('a')" in (adv["calls"] / "stdin.1").read_text()


@posix_only
def test_secret_looking_files_are_not_attached(adv):
    env, calls, root = adv["env"], adv["calls"], adv["root"]
    (root / ".env").write_text("TOKEN=s3cret-env", encoding="utf-8")
    (root / "id_rsa").write_text("s3cret-key", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("url = https://s3cret-git@x", encoding="utf-8")
    (root / "server.pem").write_text("s3cret-pem", encoding="utf-8")
    (root / "aws_credentials").write_text("s3cret-aws", encoding="utf-8")
    out = am.ask("Which?", "ctx", [".env", ".git/config", "server.pem",
                                   "aws_credentials", "a.py"], env, str(root))
    stdin = (calls / "stdin.1").read_text()
    assert "s3cret" not in stdin and "print('a')" in stdin
    assert "looks like a secret" in out
    am.ask("Which?", "ctx", ["id_rsa"], env, str(root))
    assert "s3cret" not in (calls / "stdin.2").read_text()


def test_tool_description_asks_what_breaks_it():
    d = am.TOOL["description"]
    assert "what input or situation breaks it" in d
    assert "cannot search the codebase" in d


def test_int_keeps_zero_and_defaults_negative_or_junk():
    assert am._int("0", 4) == 0
    assert am._int("7", 4) == 7
    assert am._int("-1", 4) == 4
    assert am._int("x", 4) == 4
    assert am._int(None, 4) == 4
    assert am._int("", 4) == 4


def test_int_non_utf8_text_defaults_and_is_not_zero():
    # A non-UTF-8 byte in the environment reaches the server as a surrogate escape: junk.
    assert am._int("\udcff", 4) == 4


@posix_only
def test_budget_zero_is_a_spent_budget_not_the_default(adv):
    adv["env"]["QA_ADVISOR_MAX_CALLS"] = "0"
    with pytest.raises(am.Unavailable, match="budget of 0 advisor calls"):
        am.ask("q", "", None, adv["env"], str(adv["root"]))
    assert not list(adv["calls"].glob("argv.*"))             # never reached claude


@posix_only
def test_unset_or_empty_budget_still_means_four(adv):
    adv["env"]["QA_ADVISOR_MAX_CALLS"] = ""
    am.ask("q", "", None, adv["env"], str(adv["root"]))
    assert len(records(adv["state"])) == 1


@posix_only
def test_timeout_zero_still_means_the_default(adv):
    # only the BUDGET keeps 0; a 0-second timeout would kill every call at once
    adv["env"]["QA_ADVISOR_TIMEOUT"] = "0"
    am.ask("q", "", None, adv["env"], str(adv["root"]))
    assert len(records(adv["state"])) == 1


def test_brief_head_asks_for_a_numbered_list_and_a_run_line():
    h = am.BRIEF_HEAD
    assert "numbered list of findings" in h and "at most 350 words" in h
    assert "'RUN: <one command or check>'" in h
    assert "premise is wrong" in h and "finding 1 says exactly that" in h
    assert "which option you would take" not in h


def test_tool_description_names_the_advice_response_block():
    d = am.TOOL["description"]
    assert "ADVICE RESPONSE block" in d and "DONE or REJECTED" in d
    assert "not evidence" in d


@posix_only
def test_ask_limit_argument_replaces_the_context_cap(adv):
    big = "c" * (am.MAX_CONTEXT + 500)
    with pytest.raises(am.Refused, match="the limit is 12000"):
        am.ask("q", big, None, adv["env"], str(adv["root"]))
    out = am.ask("q", big, None, adv["env"], str(adv["root"]), limit=am.MAX_CONTEXT + 1000)
    assert "Take option A" in out
    with pytest.raises(am.Refused, match="the limit is 100"):
        am.ask("q", "c" * 101, None, adv["env"], str(adv["root"]), limit=100)


# ------------------------------------------------- the watch usage ledger (watch.py)

def ledger(tmp_path):
    """The ledger lines the advisor appended under this test's cache dir."""
    p = tmp_path / "cache" / "qwen-agent" / "claude-calls.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]


@posix_only
def test_ask_records_the_call_in_the_watch_ledger(adv, tmp_path, monkeypatch):
    """Every real Claude call the advisor makes also lands in lib/watch.py's durable
    usage ledger: the -r role that asked (QA_ROLE), the call name (QA_CLAUDE_CALL),
    the registered run's id (QWEN_WATCH_ID), the model, cost, seconds and verdict --
    and NOTHING else: the question, the context, the answer and the attached path
    never reach the file."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("QWEN_WATCH_ID", raising=False)        # the fallback must be clean:
    monkeypatch.delenv("QWEN_WATCH_PARENT", raising=False)    # only these two envs decide run
    env = dict(adv["env"], QA_ROLE="auditor", QWEN_WATCH_ID="ab12cd34ef56",
               QA_CLAUDE_CALL="rescue")
    am.ask("Why does F2 break? LEDGER-SECRET-QUESTION", "LEDGER-SECRET-CONTEXT",
           ["a.py"], env, str(adv["root"]))
    env2 = {k: v for k, v in adv["env"].items()               # a second call, plain ask,
            if k not in ("QWEN_WATCH_ID", "QWEN_WATCH_PARENT")}  # under no run at all
    env2["QA_ROLE"] = "coder"
    am.ask("q2", "", None, env2, str(adv["root"]))
    recs = ledger(tmp_path)
    assert [(r["kind"], r["call"], r["role"], r["model"], r["cost_usd"], r["ok"],
             r["run"]) for r in recs] == [
        ("advisor", "rescue", "auditor", "claude-opus-test", 0.12, True, "ab12cd34ef56"),
        ("advisor", "ask", "coder", "claude-opus-test", 0.12, True, None)]
    assert all(set(r) == {"t", "kind", "call", "role", "model", "cost_usd", "seconds",
                          "ok", "run"} for r in recs)
    raw = (tmp_path / "cache" / "qwen-agent" / "claude-calls.jsonl").read_text(
        encoding="utf-8")
    for secret in ("LEDGER-SECRET", "Take option A", "a.py", "question", "context"):
        assert secret not in raw


@posix_only
def test_ask_records_an_unavailable_call_as_not_ok(adv, tmp_path, monkeypatch):
    """A call claude could not answer is still a call: it lands with ok:false and no
    cost (the ledger's unpriced count is what these feed)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    env = dict(adv["env"], FAKE_ADV_MODE="err", QA_ROLE="mechanic")
    with pytest.raises(am.Unavailable, match="reported an error"):
        am.ask("q", "", None, env, str(adv["root"]))
    [rec] = ledger(tmp_path)
    assert (rec["kind"], rec["call"], rec["role"], rec["ok"], rec["cost_usd"]) == \
        ("advisor", "ask", "mechanic", False, None)


@posix_only
def test_advisor_answers_when_the_watch_ledger_cannot_be_written_or_imported(adv,
                                                                             monkeypatch):
    """The ledger is a convenience: a watch.py that cannot be imported at all (both
    spellings) may not break the advisor, and a ledger path that cannot be opened
    costs the line only -- the answer comes back exactly as it did before."""
    import lib as lib_pkg
    monkeypatch.delattr(lib_pkg, "watch", raising=False)      # the attribute path first...
    monkeypatch.setitem(sys.modules, "lib.watch", None)       # ...then `from lib import watch`
    monkeypatch.setitem(sys.modules, "watch", None)           # ...and so does `import watch`
    out = am.ask("q", "", None, adv["env"], str(adv["root"]))
    assert out.startswith("ADVICE (")
    assert len(records(adv["state"])) == 1                   # the run's own record stands
    monkeypatch.undo()
    from lib import watch
    monkeypatch.setattr(watch, "claude_ledger_path", lambda: "/dev/null/nope/ledger")
    out = am.ask("q again", "", None, adv["env"], str(adv["root"]))
    assert out.startswith("ADVICE (")
    assert len(records(adv["state"])) == 2


# ---------------------------------------------------------------- the lock and a dead holder

def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", ""])
    p.wait()
    return p.pid


def plant_lock(state, pid=None, age=0):
    lock = state / "lock"
    lock.mkdir(parents=True)
    if pid is not None:
        (state / "lock.pid").write_text(str(pid))
    os.utime(lock, (time.time() - age,) * 2)


def test_a_dead_holders_lock_is_taken_over_at_once(tmp_path):
    plant_lock(tmp_path, dead_pid())
    (tmp_path / "count").write_text("1")
    t0 = time.monotonic()
    am._lock(str(tmp_path), 20)
    assert time.monotonic() - t0 < 2
    assert (tmp_path / "lock.pid").read_text() == str(os.getpid())
    assert am._count(str(tmp_path)) == 1                   # the cut call stays spent
    am._unlock(str(tmp_path))
    assert not (tmp_path / "lock").exists() and not (tmp_path / "lock.pid").exists()


def test_a_live_holders_lock_is_waited_for(tmp_path):
    plant_lock(tmp_path, os.getpid(), age=3600)
    with pytest.raises(am.Unavailable, match="still running"):
        am._lock(str(tmp_path), 1)
    assert (tmp_path / "lock").exists()


@pytest.mark.parametrize("pid", [None, ""])
def test_a_lock_without_a_pid_goes_by_its_age(tmp_path, pid):
    plant_lock(tmp_path / "young", pid)
    with pytest.raises(am.Unavailable, match="still running"):
        am._lock(str(tmp_path / "young"), 1)
    plant_lock(tmp_path / "old", pid, age=62)
    am._lock(str(tmp_path / "old"), 1)


@pytest.mark.skipif(os.name != "nt", reason="POSIX deletes a folder at once")
def test_a_lock_folder_still_being_deleted_is_retried(tmp_path, monkeypatch):
    real, denied = os.mkdir, [3]

    def mkdir(path, *a):
        if denied[0]:
            denied[0] -= 1
            raise PermissionError(13, "Access is denied")
        real(path, *a)

    monkeypatch.setattr(am.os, "mkdir", mkdir)
    am._lock(str(tmp_path), 600)
    assert (tmp_path / "lock").exists()
    am._unlock(str(tmp_path))
    denied[0] = 10 ** 9                                    # a folder we may not write in
    with pytest.raises(PermissionError):
        am._lock(str(tmp_path), 600)


def test_a_filesystem_without_flock_only_means_not_broken(tmp_path, monkeypatch):
    from lib import testrun

    def no_flock(_fd):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(testrun, "_try_lock", no_flock)
    plant_lock(tmp_path, dead_pid())
    with pytest.raises(am.Unavailable, match="still running"):
        am._lock(str(tmp_path), 1)


def test_a_failed_call_releases_the_lock(tmp_path):
    env = {"QA_ADVISOR_STATE": str(tmp_path), "QA_ADVISOR_MAX_CALLS": "0"}
    with pytest.raises(am.Unavailable, match="budget"):
        am.ask("q", "", None, env, str(tmp_path))
    assert not (tmp_path / "lock").exists() and not (tmp_path / "lock.pid").exists()


# Takes the lock again and again, each time leaving it as a killed holder would: with the
# pid of a process that is gone. Two holders at once show up as a failed O_EXCL create.
RACER = r'''import os, sys
sys.path.insert(0, sys.argv[1])
from lib import advisor_mcp as am
state, dead = sys.argv[2], sys.argv[3]
am.time.sleep = lambda s, real=am.time.sleep: real(0.001)

def patient(path, flags):                    # Windows denies a file still being deleted
    while True:
        try:
            return os.open(path, flags)
        except PermissionError:
            am.time.sleep(0)

for _ in range(int(sys.argv[4])):
    am._lock(state, 60)
    inside = os.path.join(state, "inside")
    os.close(patient(inside, os.O_CREAT | os.O_EXCL))
    with open(os.path.join(state, "taken"), "a") as fh:
        fh.write("x")
    os.unlink(inside)
    fd = patient(os.path.join(state, "lock.pid"), os.O_CREAT | os.O_WRONLY | os.O_TRUNC)
    os.write(fd, dead.encode())
    os.close(fd)
'''


def test_two_waiters_never_both_take_a_dead_holders_lock(tmp_path):
    dead, rounds = str(dead_pid()), 40
    plant_lock(tmp_path, dead)
    procs = [subprocess.Popen([sys.executable, "-c", RACER, LIB, str(tmp_path), dead,
                               str(rounds)], stderr=subprocess.PIPE, text=True)
             for _ in range(4)]
    try:
        for p in procs:
            _out, err = p.communicate(timeout=60)
            assert p.returncode == 0, err
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    assert (tmp_path / "taken").read_text() == "x" * (4 * rounds)
