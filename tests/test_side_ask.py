"""lib/side_ask.py: one question answered by a tool-less fork of the agent's session.

The fork is played by tests/fake_claude_stream.py (it acts as one when --fork-session is
in its argv; FAKE_SIDE_MODE picks what it answers, FAKE_SIDE_FILE records each call).
"""
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from lib import notes, side_ask
from test_cli import BASH

FAKE = pathlib.Path(__file__).resolve().parent / "fake_claude_stream.py"
ARGV = ["claude", "-p", "--model", "M", "--allowed-tools", "Bash,Edit", "--disallowedTools", "X",
        "--effort", "high", "--setting-sources", "user", "--autocompact", "90", "--tools", "Bash",
        "--mcp-config", "m.json", "--settings", "s.json", "--append-system-prompt", "SYS",
        "--permission-mode", "acceptEdits", "--restricted", "--add-dir", "D", "--resume", "old"]


def ours(sid):
    """What makes the call a powerless fork, whatever the agent's own flags are."""
    return ["-p", "--tools", "", "--strict-mcp-config", "--settings",
            '{"disableAllHooks": true}', "--resume", sid, "--fork-session",
            "--no-session-persistence", "--output-format", "json"]


def test_side_argv_keeps_the_model_and_nothing_that_acts():
    assert side_ask.side_argv(ARGV, "SID") == [
        "claude"] + ours("SID") + ["--restricted",
        "--model", "M", "--effort", "high", "--setting-sources", "user",
        "--autocompact", "90", "--append-system-prompt", "SYS", "--add-dir", "D"]


@pytest.mark.parametrize("system", ["two\nlines", 'a "quoted" {"x":1} word'])
def test_side_argv_survives_a_shell_script_claude(tmp_path, system):
    # npm's claude is a #! script: on Windows its arguments go through Git Bash's parsing
    shim = tmp_path / "claude"
    shim.write_bytes(b'#!/usr/bin/env bash\nprintf "[%s]\\n" "$@"\n')
    argv = side_ask.side_argv([BASH, shim.as_posix(), "--append-system-prompt", system], "S")
    out = subprocess.run(argv, stdout=subprocess.PIPE, encoding="utf-8", timeout=60).stdout
    assert out.splitlines()[:12] == ["[%s]" % a for a in ours("S")]


def test_side_argv_does_not_add_restricted():
    assert "--restricted" not in side_ask.side_argv(["claude", "--model", "M"], "S")


def test_side_argv_keeps_an_interpreter_prefix():
    assert side_ask.side_argv(["python", "fake.py", "--model", "M"], "S")[:4] == \
        ["python", "fake.py", "-p", "--tools"]


def test_side_argv_drops_a_flag_it_does_not_know():
    assert "--new-power" not in side_ask.side_argv(["claude", "--new-power", "x"], "S")


@pytest.mark.parametrize("extra, kept", [
    (["--model=M", "--new-power=x"], ["--model=M"]),
    (["--new-power", "a", "b", "--effort", "low"], ["--effort", "low"]),
    (["-p", "stray prompt"], []),
    (["--restricted", "stray"], ["--restricted"]),
    (["--append-system-prompt", "- a dash list"], ["--append-system-prompt", "- a dash list"]),
    (["--model", "M", "--", "--effort", "high", "the prompt"], ["--model", "M"]),
    (["--model", "--", "the prompt"], []),
    (["--effort"], []),
])
def test_side_argv_whitelist(extra, kept):
    assert side_ask.side_argv(["claude"] + extra, "S") == ["claude"] + ours("S") + kept


@pytest.mark.parametrize("argv, sid", [
    (ARGV, "old"),
    (["claude", "--resume=abc"], "abc"),
    (["claude", "--model", "M"], None),
    (["claude", "--resume"], None),
    (["claude", "--", "--resume", "no"], None),
    (["claude", "--append-system-prompt", "--resume", "x"], None),
])
def test_resume_id(argv, sid):
    assert side_ask.resume_id(argv) == sid


def test_side_prompt_wording():
    p = side_ask.side_prompt("how far?", "page", 0)
    assert p.startswith("[Side question from the watch page at ")
    assert p.endswith("]\nhow far?")
    for need in ("You have no tools here", "shows no result, or is reported as interrupted, is still running in the main session",
                 "will not see this exchange", "cannot act or pass anything on",
                 "sent as a Note"):
        assert need in p
    assert side_ask.side_prompt("x", None, 0).startswith("[Side question from main at ")
    assert side_ask.side_prompt("x", None, 0).startswith(notes.HEADER_PREFIXES)
    assert "at %s. " % notes.fmt_clock(0) in p


# ---------------------------------------------------------------- run
@pytest.fixture
def fork(tmp_path, monkeypatch):
    """The fake as the side call would launch it; .calls() is what reached it."""
    record = tmp_path / "side.jsonl"
    monkeypatch.setenv("FAKE_SIDE_FILE", str(record))
    monkeypatch.delenv("FAKE_SIDE_MODE", raising=False)
    monkeypatch.delenv("FAKE_GATE_DIR", raising=False)
    monkeypatch.delenv("FAKE_MARKER_DIR", raising=False)

    class Fork:
        argv = side_ask.side_argv([sys.executable, str(FAKE), "--model", "M"], "S")

        def mode(self, name):
            monkeypatch.setenv("FAKE_SIDE_MODE", name)

        def calls(self):
            with open(str(record), encoding="utf-8") as fh:
                return [json.loads(line) for line in fh]

    return Fork()


def reason_of(argv, prompt="q", timeout=20, on_spawn=None):
    with pytest.raises(side_ask.SideError) as caught:
        side_ask.run(argv, prompt, timeout, on_spawn=on_spawn)
    return caught.value.reason


def python(code):
    return [sys.executable, "-c", code]


def assert_gone(pid):
    deadline = time.time() + 5
    while notes.pid_alive(pid):
        assert time.time() < deadline, "pid %d is still alive" % pid
        time.sleep(0.05)


def test_run_returns_the_answer_and_its_usage(fork):
    assert side_ask.run(fork.argv, "how far?", 20) == {
        "text": "side answer", "usage": {"input_tokens": 50, "output_tokens": 5}}
    call, = fork.calls()
    assert (call["argv"], call["stdin"]) == (fork.argv[2:], "how far?")


@pytest.mark.parametrize("mode, reason", [
    ("error", "error result"), ("empty", "empty answer"),
    ("garbage", "unreadable output"), ("fail", "exit 1")])
def test_run_reports_why_there_is_no_answer(fork, mode, reason):
    fork.mode(mode)
    assert reason_of(fork.argv).startswith(reason)
    assert len(fork.calls()) == 1                    # none of these is retried


def test_run_kills_a_call_that_takes_too_long(fork):
    fork.mode("hang")
    procs = []
    started = time.monotonic()
    assert reason_of(fork.argv, timeout=1, on_spawn=procs.append).startswith("timeout")
    assert time.monotonic() - started < 10
    assert_gone(procs[0].pid)


def test_a_long_prompt_goes_over_stdin(fork):
    prompt = "é" * 40000
    side_ask.run(fork.argv, prompt, 20)
    call = fork.calls()[0]
    assert call["stdin"] == prompt
    assert not any("é" in arg for arg in call["argv"])


def test_a_session_not_written_yet_is_retried(fork):
    fork.mode("noconv_once")
    assert side_ask.run(fork.argv, "q", 20)["text"] == "side answer"
    assert len(fork.calls()) == 2


def test_the_retries_end_with_the_timeout():
    spawned = []
    argv = python("import sys; sys.exit('No conversation found with session ID: X')")
    started = time.monotonic()
    # the last retry may get too little of the deadline to finish: "timeout" then
    assert reason_of(argv, timeout=6, on_spawn=spawned.append) in ("exit 1", "timeout")
    assert time.monotonic() - started < 20
    assert len(spawned) >= 2


def test_a_missing_program_is_a_side_error(tmp_path):
    assert reason_of([str(tmp_path / "no-such-claude")]).startswith("cannot start")


def test_a_child_that_never_reads_stdin():
    prompt = "x" * 1000000                           # far past any pipe buffer
    assert reason_of(python("import sys; sys.exit(3)"), prompt) == "exit 3"
    assert reason_of(python("import time; time.sleep(60)"), prompt, timeout=1) == "timeout"


def test_a_kill_from_another_thread_is_a_side_error(fork):
    fork.mode("hang")

    def kill_soon(proc):
        threading.Timer(0.5, side_ask.kill, (proc,)).start()

    started = time.monotonic()
    assert reason_of(fork.argv, on_spawn=kill_soon).startswith("exit ")
    assert time.monotonic() - started < 10


def test_an_on_spawn_that_raises_leaves_no_child(fork):
    fork.mode("hang")
    procs = []

    def boom(proc):
        procs.append(proc)
        raise KeyError("boom")

    with pytest.raises(KeyError):
        side_ask.run(fork.argv, "q", 20, on_spawn=boom)
    assert_gone(procs[0].pid)


def test_an_os_error_of_the_callback_is_not_a_failed_start(fork):
    def boom(_proc):
        raise OSError("not a spawn problem")

    with pytest.raises(OSError, match="not a spawn problem"):
        side_ask.run(fork.argv, "q", 20, on_spawn=boom)


GRANDCHILD = (
    "import subprocess, sys, time\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
    "time.sleep(60)\n")


def test_timeout_takes_a_grandchild_holding_the_output_with_it(tmp_path):
    pidfile = tmp_path / "pid"
    started = time.monotonic()
    try:
        assert reason_of(python(GRANDCHILD) + [str(pidfile)], timeout=5) == "timeout"
        assert time.monotonic() - started < 20
        assert_gone(int(pidfile.read_text()))
    finally:
        with contextlib.suppress(OSError, ValueError):   # a failed test leaves nothing
            pid = int(pidfile.read_text())
            if notes.pid_alive(pid):
                os.kill(pid, 9)
