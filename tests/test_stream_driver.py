"""lib/stream_driver.py, phase 1: the driver between qwen-agent.sh and claude.

Every test drives the real driver as a child process (sys.executable DRIVER ... --
sys.executable tests/fake_claude_stream.py) and steers the fake with its env knobs:
FAKE_STREAM_MODE, FAKE_MARKER_DIR (witnesses the test waits on), FAKE_GATE_DIR
(parking lots the test releases) and FAKE_LINES_FILE (exactly what arrived on the
fake's stdin). Notes enter through lib/notes.py's own queue_note into the test's
inbox; nothing is timed by sleeping -- every wait is a marker/pid poll with a
generous deadline, and every driver is killed in a finally.
"""
import contextlib
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import types
from unittest import mock

import pytest

from lib import msgdir, notes, side_ask, stream_driver, supervisor

ROOT = pathlib.Path(__file__).resolve().parents[1]
DRIVER = ROOT / "skill" / "local-auditor" / "lib" / "stream_driver.py"
FAKE = ROOT / "tests" / "fake_claude_stream.py"
RUN_ID = "a1b2c3d4e5f6"        # a watch id as watch.ID_RE demands: 12 lowercase hex

RECORD_KEYS = {"type", "subtype", "is_error", "num_turns", "duration_ms", "result",
               "session_id", "usage", "total_cost_usd", "permission_denials",
               "stream", "notes_delivered", "note_ids"}


def pid_gone(pid):
    """True when the pid is provably dead (POSIX os.kill(pid, 0); only the POSIX-
    guarded tests call it, so the Windows semantics never come up)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


class Run:
    """One driver launch under test: an inbox, the fake's env, and the Popen.

    The child env is built from scratch (every QWEN_*/CLAUDE_*/ANTHROPIC_* developer
    setting goes), so nothing outside the test reaches the driver or the fake. With
    start=False the Popen is deferred: a test that must plant files in new/ (or take
    the spawn-failure SENTINEL route) writes them first, then calls launch()."""

    def __init__(self, tmp_path, *, mode="ok", prompt="fix the bug", defer=False,
                 poll="100", cap=None, activity=False, lines=True, gated=True,
                 claude_argv=None, env_extra=None, start=True, msg_dir=False):
        self.tmp = pathlib.Path(tmp_path)
        self.tmp.mkdir(parents=True, exist_ok=True)     # Run(tmp_path/"sub") is legitimate
        self.inbox = self.tmp / "inbox"
        notes.init_inbox(str(self.inbox))
        self.raw = self.tmp / "raw.jsonl"
        self.prompt = prompt
        self.prompt_file = self.tmp / "prompt.txt"
        self.prompt_file.write_text(prompt, encoding="utf-8")
        self.marker_dir = self.tmp / "markers"
        self.marker_dir.mkdir(parents=True, exist_ok=True)
        self.gate_dir = self.tmp / "gates"
        self.gate_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.tmp / "fake.pid"
        self.lines_file = self.tmp / "lines.jsonl"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("QWEN_", "CLAUDE_", "ANTHROPIC_"))}
        env["FAKE_STREAM_MODE"] = mode
        env["FAKE_MARKER_DIR"] = str(self.marker_dir)
        env["FAKE_PID_FILE"] = str(self.pid_file)
        env["FAKE_LINES_FILE"] = str(self.lines_file)          # always: the witness file
        self.side_file = self.tmp / "side.jsonl"
        env["FAKE_SIDE_FILE"] = str(self.side_file)
        env["QWEN_CONFIG"] = str(self.tmp / "no-config")       # never the developer's own
        env["QWEN_NOTE_POLL"] = poll
        env["PYTHONIOENCODING"] = "utf-8"
        if gated:
            env["FAKE_GATE_DIR"] = str(self.gate_dir)
        if cap is not None:
            env["QWEN_NOTE_MAX_PER_RUN"] = str(cap)
        if activity:
            env["QWEN_WATCH_ACTIVITY"] = str(self.tmp / "activity.jsonl")
        env.update(env_extra or {})
        self.env = env
        argv = [sys.executable, str(DRIVER), "--inbox", str(self.inbox),
                "--prompt-file", str(self.prompt_file), "--raw", str(self.raw)]
        if defer:
            argv.append("--defer-on-end")
        self.msg = str(self.tmp / "msg") if msg_dir else None
        if msg_dir:
            msgdir.init_msgdir(self.msg)
            argv += ["--msg-dir", self.msg]
        argv.append("--")
        argv += list([sys.executable, str(FAKE)] if claude_argv is None else claude_argv)
        self.argv = argv
        self.p = None
        self.rc = None
        self.stderr = ""
        if start:
            self.launch()

    def launch(self):
        """Start the driver; every test that deferred with start= must call this."""
        self.p = subprocess.Popen(self.argv, env=self.env, cwd=str(self.tmp),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  stdin=subprocess.DEVNULL, text=True,
                                  encoding="utf-8", errors="replace")
        return self

    # ------------------------------------------------------------- witnesses
    def _poll_until(self, pred, timeout, message):
        deadline = time.monotonic() + timeout
        while not pred():
            if time.monotonic() >= deadline:
                raise AssertionError("%s (after %.0f s); inbox: %r; log: %r" % (
                    message, timeout,
                    {d: self.files(d) for d in (notes.NEW, notes.DELIVERED, notes.UNDELIVERED)},
                    self.log()))
            time.sleep(0.05)

    def marker(self, name, timeout=20):
        """Wait for the fake to reach a step: its atomic marker file in marker_dir."""
        self._poll_until(lambda: (self.marker_dir / name).exists(), timeout,
                         "no marker %s" % name)

    def gate(self, name):
        """Release one of the fake's parking lots."""
        (self.gate_dir / name).touch()

    def queue(self, text="please steer", addr=RUN_ID, urgent=False):
        """Queue one note into the inbox through the very library the driver reads."""
        return notes.queue_note(str(self.inbox), addr, text, urgent=urgent)

    def ask(self, text="how far?", via=None):
        return notes.queue_note(str(self.inbox), RUN_ID, text, kind="ask", via=via)

    def log(self):
        return notes.read_log(str(self.inbox))

    def trail(self, note_id):
        """One note's log as [(state, reason or None), ...]."""
        return [(r["state"], r.get("reason")) for r in self.log() if r["id"] == note_id]

    def reply(self, note_id):
        return msgdir.read_reply(self.msg, note_id)

    def files(self, state):
        return sorted(os.listdir(str(self.inbox / state)))

    def received(self):
        """The parsed FAKE_LINES_FILE: one dict per user or control_request
        line the fake received."""
        return self._json_lines(self.lines_file)

    def side_calls(self):
        """The parsed FAKE_SIDE_FILE: {"argv", "stdin", "pid"} per side call started."""
        return self._json_lines(self.side_file)

    @staticmethod
    def _json_lines(path):
        if not path.exists():
            return []
        out = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if raw:
                with contextlib.suppress(ValueError):       # a line caught mid-write
                    out.append(json.loads(raw))
        return out

    def pids(self):
        return json.loads(self.pid_file.read_text(encoding="utf-8"))

    def wait_for(self, pred, timeout=20):
        self._poll_until(pred, timeout, "condition never became true")

    # ------------------------------------------------------------- lifecycle
    def _recorded_pids(self):
        try:
            data = json.loads(self.pid_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        return [v for v in (data.get("pid"), data.get("child_pid")) if isinstance(v, int)]

    def _kill_all(self):
        with contextlib.suppress(OSError):
            if self.p is not None and self.p.poll() is None:
                self.p.kill()
        for pid in self._recorded_pids() + [c["pid"] for c in self.side_calls()]:
            with contextlib.suppress(OSError):
                # Windows has no SIGKILL; there os.kill with SIGTERM calls
                # TerminateProcess -- the same hard kill.
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))

    def wait(self, timeout=25):
        """The driver's exit code; a driver that will not exit is killed and the test
        fails with 'driver hung' instead of hanging the suite."""
        try:
            self.rc = self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._kill_all()
            with contextlib.suppress(Exception):
                self.p.wait(timeout=10)
            self.stderr = self._read_stderr()
            raise AssertionError("driver hung; its stderr:\n%s" % self.stderr[-6000:])
        self.stderr = self._read_stderr()
        return self.rc

    def _read_stderr(self):
        if self.p is None or self.p.stderr is None:
            return ""
        try:
            return self.p.stderr.read()
        except (OSError, ValueError):
            return ""

    def dead(self, pid, timeout=5):
        self.wait_for(lambda: pid_gone(pid), timeout)

    def record(self):
        """The single JSON line of $RAW."""
        lines = [ln for ln in self.raw.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 1, "raw is not exactly one record: %r" % lines
        return json.loads(lines[0])

    def cleanup(self):
        self._kill_all()
        if self.p is not None:
            with contextlib.suppress(Exception):
                self.p.wait(timeout=10)
            with contextlib.suppress(OSError):
                self.p.stderr.close()


# ================================================================ notes in, one record out

def test_note_mid_turn_forwarded_echoed_logged_and_merged(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="0.2", activity=True)
    try:
        run.marker("m_tool_waited")
        nid = run.queue("please steer")
        run.marker("m_note_got")                 # the parked fake drained + echoed it
        run.gate("g_tool")
        run.gate("g_result1")
        assert run.wait() == 0
        got = run.received()
        assert len(got) == 2                        # the prompt, then the note: nothing else
        assert got[0]["message"]["content"] == "fix the bug"
        assert set(got[1]) == {"type", "message"}   # no other note keys leak into the line
        assert set(got[1]["message"]) == {"role", "content"}
        assert re.fullmatch(r"\[Note from main at \d{2}:\d{2}:\d{2} local time\]\n"
                            r"please steer", got[1]["message"]["content"]), repr(got[1])
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued", "delivered"]
        for rec in recs:
            assert "reason" not in rec
            assert rec["to"] == RUN_ID and rec["from"] == "main"
            assert rec["len"] == len("please steer")
        log_bytes = (run.inbox / notes.LOG_FILE).read_bytes()
        act_bytes = (run.tmp / "activity.jsonl").read_bytes()
        assert b"please steer" not in log_bytes     # the text is never in the log...
        assert b"please steer" not in act_bytes     # ...nor in the activity line
        act = [json.loads(ln) for ln in act_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(act) == 1
        assert {k: v for k, v in act[0].items() if k != "t"} == {
            "ev": "note", "id": nid, "from": "main", "len": len("please steer")}
        assert sorted(os.listdir(str(run.inbox / notes.DELIVERED))) == [nid + ".json"]
        assert os.listdir(str(run.inbox / notes.NEW)) == []
        rec = run.record()
        assert rec["type"] == "result" and rec["is_error"] is False
        assert rec["session_id"] == "fake-stream-session-1"
        assert rec["num_turns"] == 1 and rec["duration_ms"] == 41
        assert rec["usage"]["input_tokens"] == 100 and rec["usage"]["output_tokens"] == 10
        assert rec["usage"]["cache_read_input_tokens"] == 5
        assert rec["usage"]["cache_creation"] == {"ephemeral_5m_input_tokens": 7}
        assert rec["total_cost_usd"] == 0.01
        assert rec["stream"] is True
        assert rec["notes_delivered"] == 1 and rec["note_ids"] == [nid]
        assert len(rec["permission_denials"]) == 2
        assert set(rec) == RECORD_KEYS
    finally:
        run.cleanup()


def test_note_header_uses_the_queued_time(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="0.2")
    try:
        run.marker("m_tool_waited")
        nid = run.queue("please steer")
        # the file as it sits in new/ BEFORE the driver's move: its t is the queued time
        body = json.loads((run.inbox / notes.NEW / ("%s.json" % nid)).read_text(
            encoding="utf-8"))
        run.marker("m_note_got")
        run.gate("g_tool")
        run.gate("g_result1")
        assert run.wait() == 0
        got = run.received()
        assert got[1]["message"]["content"] == (
            "[Note from main at %s local time]\nplease steer" % notes.fmt_clock(body["t"]))
    finally:
        run.cleanup()


def test_merge_two_turns_sums_and_dedups(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="100")
    try:
        run.marker("m_tool1")
        run.gate("g_tool")
        run.marker("m_pre_result1")
        time.sleep(1.0)   # let any late wake of the prompt echo run its scan while the
                          # inbox is still empty: from here the only wake is result 1's
        nid = run.queue()                            # invisible to the 100 s poll
        run.gate("g_result1")                        # the DRAIN scan forwards it: turn 2
        assert run.wait() == 0
        rec = run.record()
        assert rec["num_turns"] == 2
        assert rec["duration_ms"] == 83              # 41 + 42, per turn, summed
        assert rec["usage"]["input_tokens"] == 300   # 100 + 200
        assert rec["usage"]["output_tokens"] == 30
        assert rec["usage"]["cache_read_input_tokens"] == 10
        assert rec["usage"]["cache_creation"] == {"ephemeral_5m_input_tokens": 7}
        assert rec["total_cost_usd"] == 0.02         # LAST: the cost is cumulative
        assert rec["notes_delivered"] == 1 and rec["note_ids"] == [nid]
        den = rec["permission_denials"]
        assert len(den) == 3                         # tu-1 de-duplicated, both Reads kept
        assert sum(1 for d in den if d.get("tool_use_id") == "tu-1") == 1
        assert sum(1 for d in den if d.get("tool_name") == "Read") == 2
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued", "delivered"]
        assert sorted(os.listdir(str(run.inbox / notes.DELIVERED))) == [nid + ".json"]
    finally:
        run.cleanup()


def test_noteless_run_adds_only_stream_keys(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="100")
    try:
        run.marker("m_prompt_echoed")
        run.gate("g_tool")
        run.gate("g_result1")
        assert run.wait() == 0
        rec = run.record()
        assert rec["notes_delivered"] == 0 and rec["note_ids"] == []
        assert rec["num_turns"] == 1 and rec["total_cost_usd"] == 0.01
        assert set(rec) == RECORD_KEYS
        log_path = run.inbox / notes.LOG_FILE
        assert not log_path.exists() or log_path.read_bytes().strip() == b""
    finally:
        run.cleanup()


# ================================================================ the close rule (P1)

def test_close_mid_turn_note_keeps_one_turn(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="0.2")
    try:
        run.marker("m_tool_waited")
        nid = run.queue("please steer")
        run.marker("m_note_got")                  # echoed by the parked gate: no turn
        run.gate("g_tool")
        run.gate("g_result1")
        assert run.wait() == 0                       # the driver closed stdin by itself
        rec = run.record()
        assert rec["num_turns"] == 1                 # exactly one result merged
        assert rec["notes_delivered"] == 1 and rec["note_ids"] == [nid]
        assert not (run.marker_dir / "m_result2").exists()   # never a second turn
    finally:
        run.cleanup()


def test_close_note_just_before_result_starts_turn_two(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="100")
    try:
        run.marker("m_tool1")
        run.gate("g_tool")
        run.marker("m_pre_result1")
        time.sleep(1.0)                              # as in the merge test: no stale wake
        run.queue()                                  # queued just before result 1
        run.gate("g_result1")
        assert run.wait() == 0
        rec = run.record()                           # the driver forwarded instead of closing
        assert rec["num_turns"] == 2
        assert rec["total_cost_usd"] == 0.02
        assert (run.marker_dir / "m_result2").exists()
    finally:
        run.cleanup()


def test_close_no_hang_without_notes(tmp_path):
    run = Run(tmp_path, mode="ok", gated=False, poll="1")
    try:
        assert run.wait(timeout=15) == 0             # no gates, no notes: no hang
        assert run.record()["num_turns"] == 1
    finally:
        run.cleanup()


# ================================================================ crashes and exit codes

def test_crash_before_result_leaves_raw_empty(tmp_path):
    run = Run(tmp_path, mode="crash_before_result", gated=False, poll="100")
    try:
        assert run.wait() == 1                       # claude exits 1, it propagates
        assert run.raw.exists()
        assert run.raw.read_text(encoding="utf-8") == ""   # no result ever -> empty $RAW
        assert run.log() == []                        # no note touched: no log at all
    finally:
        run.cleanup()


def test_stdout_eof_closes_stdin_and_ends_the_run(tmp_path):
    # The Windows CI hang reproduced on POSIX (fake mode eof_then_wait_stdin): the
    # fake closes its stdout for real after prompt + thinking + text and only exits
    # once the driver closes its stdin. A driver that waits for poll() alone would
    # loop on its poll interval forever here -- "driver hung". The note is planted
    # before the launch so the machine's very first forward pass takes it (stdout
    # cannot have reached EOF before the prompt is even echoed): it is written, and
    # never echoed.
    run = Run(tmp_path, mode="eof_then_wait_stdin", gated=False, poll="100",
              start=False)
    try:
        nid = run.queue()
        run.launch()
        assert run.wait() == 1                           # claude's exit 1 propagates
        assert run.raw.exists()
        assert run.raw.read_text(encoding="utf-8") == ""   # no result ever -> empty $RAW
        run.marker("m_stdin_eof")                        # the fake saw stdin close, and
                                                         # it exited before the driver did
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued", "undelivered"]
        assert recs[1]["reason"] == "crashed"            # forwarded, never echoed
        assert sorted(os.listdir(str(run.inbox / notes.UNDELIVERED))) == [nid + ".json"]
        assert os.listdir(str(run.inbox / notes.NEW)) == []
        assert os.listdir(str(run.inbox / notes.DELIVERED)) == []
    finally:
        run.cleanup()


def test_crash_mid_turn2_error_during_turn_and_crashed_note(tmp_path):
    run = Run(tmp_path, mode="crash_mid_turn2", gated=True, poll="100")
    try:
        run.marker("m_tool1")
        run.gate("g_tool")
        run.marker("m_pre_result1")
        time.sleep(1.0)                              # as in the merge test: no stale wake
        nid = run.queue()
        run.gate("g_result1")
        assert run.wait() == 1
        rec = run.record()
        assert rec["is_error"] is True
        assert rec["subtype"] == "error_during_turn"
        assert rec["num_turns"] == 1                 # only result 1 ever arrived
        assert rec["notes_delivered"] == 0 and rec["note_ids"] == []
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued", "undelivered"]
        assert recs[1]["reason"] == "crashed"
        assert sorted(os.listdir(str(run.inbox / notes.UNDELIVERED))) == [nid + ".json"]
        assert os.listdir(str(run.inbox / notes.NEW)) == []
    finally:
        run.cleanup()


@pytest.mark.parametrize("code", [126, 127])
def test_exit_code_zero_output_126_and_127(tmp_path, code):
    run = Run(tmp_path, gated=False, poll="1",
              claude_argv=[sys.executable, "-c", "import sys; sys.exit(%d)" % code])
    try:
        assert run.wait() == code                    # zero output: the retry codes pass through
        assert run.raw.exists()
        assert run.raw.read_text(encoding="utf-8") == ""
    finally:
        run.cleanup()


def test_exit_code_output_then_126_is_one(tmp_path):
    run = Run(tmp_path, mode="exit126_after_output", gated=False, poll="1")
    try:
        assert run.wait() == 1                       # it wrote output: no retry path
        assert run.raw.exists()
        assert run.raw.read_text(encoding="utf-8") == ""
    finally:
        run.cleanup()


def test_exit_code_other_propagates(tmp_path):
    run = Run(tmp_path, gated=False, poll="1",
              claude_argv=[sys.executable, "-c", "import sys; sys.exit(42)"])
    try:
        assert run.wait() == 42
        assert run.raw.exists()
        assert run.raw.read_text(encoding="utf-8") == ""
    finally:
        run.cleanup()
    run2 = Run(tmp_path / "crash1", mode="crash_before_result", gated=False, poll="1")
    try:
        assert run2.wait() == 1
    finally:
        run2.cleanup()


def test_spawn_missing_and_unexecutable(tmp_path):
    # (a) a name that cannot exist: 127, and $RAW is never touched (not even emptied)
    run = Run(tmp_path / "missing", gated=False, poll="1",
              claude_argv=["/no/such/dir/claude-xyz"], start=False)
    run.raw.write_text("SENTINEL", encoding="utf-8")
    try:
        run.launch()
        assert run.wait() == 127
        assert run.raw.read_text(encoding="utf-8") == "SENTINEL"
    finally:
        run.cleanup()
    # (b) POSIX only: a file that exists but is not executable: 126, $RAW untouched too
    if os.name == "posix":
        script = tmp_path / "noexec.sh"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o644)
        run2 = Run(tmp_path / "noexec", gated=False, poll="1", claude_argv=[str(script)],
                   start=False)
        run2.raw.write_text("SENTINEL", encoding="utf-8")
        try:
            run2.launch()
            assert run2.wait() == 126
            assert run2.raw.read_text(encoding="utf-8") == "SENTINEL"
        finally:
            run2.cleanup()


# ================================================================ signals (POSIX group kills)

POSIX_ONLY = pytest.mark.skipif(os.name != "posix",
                                reason="POSIX signal and process-group semantics")


@POSIX_ONLY
def test_signal_sigterm_exits_143_kills_group(tmp_path):
    run = Run(tmp_path, gated=True, poll="100")
    try:
        run.marker("m_tool_waited")
        pid = run.pids()["pid"]
        t0 = time.monotonic()
        run.p.send_signal(signal.SIGTERM)
        assert run.wait(timeout=10) == 143
        assert time.monotonic() - t0 < 6             # far inside the 2 s budget + slack
        run.dead(pid)                                # the fake died with its driver
        assert run.raw.read_text(encoding="utf-8") == ""   # no result yet: empty $RAW
    finally:
        run.cleanup()


@POSIX_ONLY
def test_signal_ignoreterm_killed_within_two_seconds(tmp_path):
    run = Run(tmp_path, mode="ignoreterm", gated=True, poll="100")
    try:
        run.marker("m_prompt_echoed")
        pid = run.pids()["pid"]
        run.p.send_signal(signal.SIGTERM)            # the fake shrugs it off
        assert run.wait(timeout=10) == 143           # the driver escalated to SIGKILL
        run.dead(pid)
        assert run.raw.read_text(encoding="utf-8") == ""
    finally:
        run.cleanup()


@POSIX_ONLY
def test_signal_spawn_child_leaves_no_process(tmp_path):
    run = Run(tmp_path, mode="spawn_child", gated=True, poll="100")
    try:
        run.marker("m_tool_waited")
        pids = run.pids()
        assert isinstance(pids["child_pid"], int)    # the decoy is really there
        run.p.send_signal(signal.SIGTERM)
        assert run.wait(timeout=10) == 143
        run.dead(pids["pid"])                        # the group SIGKILL took BOTH:
        run.dead(pids["child_pid"])                  # the decoy ignores SIGTERM itself
        assert run.raw.read_text(encoding="utf-8") == ""
    finally:
        run.cleanup()


# ================================================================ privacy, deadlocks, validity

def test_privacy_thinking_and_assistant_never_written(tmp_path):
    run = Run(tmp_path, mode="ok", gated=True, poll="0.2", activity=True)
    try:
        run.marker("m_tool_waited")
        run.queue("please steer")
        run.marker("m_note_got")
        run.gate("g_tool")
        run.gate("g_result1")
        assert run.wait() == 0
        banned = (b"ZZTHINKZZ", b"ZZASSISTZZ")       # the fake leaks them in events only
        for path in run.tmp.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                for token in banned:
                    assert token not in data, "%s holds %r" % (path, token)
        for token in banned:
            assert token.decode("ascii") not in run.stderr
    finally:
        run.cleanup()


def test_deadlock_one_megabyte_prompt(tmp_path):
    big = "p" * 1048576                              # 1 MiB through the stdin pipe
    run = Run(tmp_path, mode="ok", gated=False, poll="1", prompt=big)
    try:
        assert run.wait(timeout=40) == 0
        assert run.received()[0]["message"]["content"] == big
        assert run.record()["num_turns"] == 1
    finally:
        run.cleanup()


def test_deadlock_five_megabyte_stdout_line(tmp_path):
    run = Run(tmp_path, mode="big_line", gated=False, poll="1")
    try:
        assert run.wait(timeout=40) == 0             # the reader drains, never stalls
        assert run.record()["num_turns"] == 1
    finally:
        run.cleanup()


def test_invalid_note_moved_with_reason(tmp_path):
    run = Run(tmp_path, gated=False, poll="1", start=False)
    try:
        new = run.inbox / notes.NEW
        (new / "1700000000000000001-deadbe.json").write_bytes(b"{oops")
        (new / "1700000000000000002-abcdef.json").write_text(
            json.dumps({"id": "WRONG", "t": 1.0, "from": "main", "to": RUN_ID,
                        "text": "id does not match the stem"}), encoding="utf-8")
        (new / "1700000000000000003-bbbbbb.json").write_text(
            json.dumps({"id": "1700000000000000003-bbbbbb", "t": 1.0, "from": "main",
                        "to": RUN_ID, "text": "   "}), encoding="utf-8")   # empty after strip
        nid = run.queue("valid note")
        run.launch()
        assert run.wait(timeout=40) == 0
        junk = ["1700000000000000001-deadbe", "1700000000000000002-abcdef",
                "1700000000000000003-bbbbbb"]
        assert sorted(os.listdir(str(run.inbox / notes.UNDELIVERED))) == sorted(
            stem + ".json" for stem in junk)
        by_id = {}
        for rec in run.log():
            by_id.setdefault(rec["id"], []).append(rec)
        for stem in junk:
            assert [r["state"] for r in by_id[stem]] == ["undelivered"], stem
            assert by_id[stem][0]["reason"] == "invalid_note", stem
        assert [r["state"] for r in by_id[nid]] == ["queued", "delivered"]
        assert sorted(os.listdir(str(run.inbox / notes.DELIVERED))) == [nid + ".json"]
    finally:
        run.cleanup()


@POSIX_ONLY
def test_invalid_symlink_note_never_forwarded(tmp_path):
    run = Run(tmp_path, gated=False, poll="1", start=False)
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        stem = "1700000000000000004-cccccc"
        target = outside / (stem + ".json")
        target.write_text(json.dumps({"id": stem, "t": 1.0, "from": "main", "to": RUN_ID,
                                      "text": "a valid note somewhere else"}),
                          encoding="utf-8")
        link = run.inbox / notes.NEW / (stem + ".json")
        os.symlink(str(target), str(link))           # list_new skips links, touches none
        run.launch()
        assert run.wait(timeout=40) == 0
        assert os.path.islink(str(link))             # the link stands...
        assert target.exists()                       # ...and so does its target
        assert [r for r in run.log() if r["id"] == stem] == []   # never named in the log
        assert not (run.inbox / notes.UNDELIVERED / (stem + ".json")).exists()
    finally:
        run.cleanup()


# ================================================================ the per-run cap

def test_cap_20_is_the_default():
    assert stream_driver.DEFAULT_NOTE_MAX_PER_RUN == 20
    base = {"turn_in_flight": False, "pending": False, "unacked": False, "new": 0}
    assert stream_driver.close_policy(base) is True
    for key, truthy in (("turn_in_flight", True), ("pending", True),
                        ("unacked", True), ("new", 1)):
        flipped = dict(base)
        flipped[key] = truthy
        assert stream_driver.close_policy(flipped) is False, key


def test_cap_excess_notes_get_cap_reason(tmp_path):
    run = Run(tmp_path, gated=False, poll="0.2", start=False,
              env_extra={"QWEN_NOTE_MAX_PER_RUN": "3"})
    try:
        ids = [run.queue("steer around the corner %d" % i) for i in range(1, 6)]
        run.launch()
        assert run.wait(timeout=40) == 0
        rec = run.record()
        assert rec["notes_delivered"] == 3            # the budget: the first three, in order
        assert len(rec["note_ids"]) == 3
        assert set(rec["note_ids"]) <= set(ids)
        assert rec["num_turns"] <= 4                  # claude may take several in one turn
        delivered = sorted(os.listdir(str(run.inbox / notes.DELIVERED)))
        assert delivered == sorted(nid + ".json" for nid in rec["note_ids"])
        excess = [nid for nid in ids if nid not in rec["note_ids"]]
        assert sorted(os.listdir(str(run.inbox / notes.UNDELIVERED))) == sorted(
            nid + ".json" for nid in excess)
        by_id = {}
        for line in run.log():
            by_id.setdefault(line["id"], []).append(line)
        for nid in rec["note_ids"]:
            assert [r["state"] for r in by_id[nid]] == ["queued", "delivered"], nid
        for nid in excess:
            lines = by_id[nid]
            assert [r["state"] for r in lines] == ["queued", "undelivered"], nid
            assert lines[1]["reason"] == "cap", nid
    finally:
        run.cleanup()


# ================================================================ --defer-on-end (P2)

@POSIX_ONLY
def test_defer_on_end_logs_deferred_and_leaves_new(tmp_path):
    run = Run(tmp_path, mode="ignoreterm", gated=True, poll="100", defer=True)
    try:
        run.marker("m_prompt_echoed")                 # the driver is asleep on its 100 s poll
        time.sleep(1.0)                               # let the echo's wake be consumed and
                                                      # the main loop settle back into wait:
                                                      # the note must never be seen by a scan
        nid = run.queue("park this")
        run.p.send_signal(signal.SIGTERM)
        assert run.wait(timeout=10) == 143
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued", "deferred"]   # never crashed: it
        assert all("reason" not in r for r in recs)                   # was never touched
        assert sorted(os.listdir(str(run.inbox / notes.NEW))) == [nid + ".json"]
        assert os.listdir(str(run.inbox / notes.DELIVERED)) == []
        assert os.listdir(str(run.inbox / notes.UNDELIVERED)) == []
    finally:
        run.cleanup()


@POSIX_ONLY
def test_no_defer_leaves_new_unlogged(tmp_path):
    run = Run(tmp_path, mode="ignoreterm", gated=True, poll="100")
    try:
        run.marker("m_prompt_echoed")
        time.sleep(1.0)                               # as above: settle before planting
        nid = run.queue("park this")
        run.p.send_signal(signal.SIGTERM)
        assert run.wait(timeout=10) == 143
        recs = [r for r in run.log() if r["id"] == nid]
        assert [r["state"] for r in recs] == ["queued"]     # only the sender's own line:
        assert sorted(os.listdir(str(run.inbox / notes.NEW))) == [nid + ".json"]
    finally:
        run.cleanup()


# ================================================================ asks on the side

def side_run(tmp_path, side="ok", **kw):
    """A Run with a msg dir whose side calls behave as FAKE_SIDE_MODE=<side>."""
    env = dict(kw.pop("env_extra", None) or {}, FAKE_SIDE_MODE=side)
    kw.setdefault("poll", "0.2")
    return Run(tmp_path, msg_dir=True, env_extra=env, **kw)


def open_agent_gates(run):
    run.gate("g_tool")
    run.gate("g_result1")


def agent_gone(run):
    run.wait_for(lambda: not notes.pid_alive(run.pids()["pid"]))


def test_ask_is_answered_on_the_side_while_a_tool_runs(tmp_path):
    run = side_run(tmp_path)
    try:
        run.marker("m_tool_waited")
        nid = run.ask("how far are you?", via="page")
        run.wait_for(lambda: run.reply(nid))          # g_tool is still closed
        assert run.reply(nid)["text"] == "side answer"
        assert run.reply(nid)["via"] == "side"
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert [m["message"]["content"] for m in run.received()] == ["fix the bug"]
        assert run.files(notes.DELIVERED) == [nid + ".json"]
        assert run.files(notes.NEW) == []
        assert run.trail(nid) == [("queued", None), ("queued", "side"), ("delivered", "side")]
        assert msgdir.main_count(run.msg) == 0
        assert msgdir.ask_seen(run.msg, nid) is False
        call, = run.side_calls()
        assert call["argv"][call["argv"].index("--resume") + 1] == "fake-stream-session-1"
        assert call["stdin"].startswith("[Side question from the watch page at ")
        assert call["stdin"].endswith("\nhow far are you?")
        rec = run.record()
        assert rec["side_asks"] == 1
        assert rec["notes_delivered"] == 0 and rec["note_ids"] == []
        assert rec["usage"]["input_tokens"] == 150    # turn 1's 100, the side call's 50
        assert rec["usage"]["output_tokens"] == 15
        assert set(rec) == RECORD_KEYS | {"side_asks"}
        assert b"how far are you?" not in (run.inbox / notes.LOG_FILE).read_bytes()
    finally:
        run.cleanup()


def test_failed_side_call_falls_back_to_the_agent(tmp_path):
    run = side_run(tmp_path, "fail")
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_note_got")
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.received()[1]["message"]["content"].startswith("[Question from main")
        assert msgdir.ask_seen(run.msg, nid) is True
        assert run.trail(nid) == [("queued", None), ("queued", "side"),
                                  ("delivered", "side_ask_failed: exit 1")]
        assert run.reply(nid) is None
        rec = run.record()
        assert "side_asks" not in rec and rec["note_ids"] == [nid]
        assert rec["usage"]["input_tokens"] == 100
    finally:
        run.cleanup()


def test_an_ask_before_the_session_file_exists_is_retried(tmp_path):
    run = side_run(tmp_path, "noconv_once")
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.wait_for(lambda: run.reply(nid))
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.reply(nid)["via"] == "side"
        assert len(run.side_calls()) == 2
    finally:
        run.cleanup()


@pytest.mark.parametrize("kw", [
    {"msg_dir": True, "env_extra": {"QWEN_SIDE_ASK": "0"}}, {"msg_dir": False},
], ids=["side_lane_off", "no_msg_dir"])
def test_without_the_side_lane_an_ask_takes_todays_path(tmp_path, kw):
    run = Run(tmp_path, poll="0.2", **kw)
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_note_got")
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.received()[1]["message"]["content"].startswith("[Question from main")
        assert run.trail(nid) == [("queued", None), ("delivered", None)]
        assert run.side_calls() == []
        rec = run.record()
        assert rec["note_ids"] == [nid] and set(rec) == RECORD_KEYS
        if run.msg:
            assert msgdir.ask_seen(run.msg, nid) and msgdir.main_count(run.msg) == 1
    finally:
        run.cleanup()


def test_side_calls_run_two_at_a_time(tmp_path):
    run = side_run(tmp_path, "gate")
    try:
        run.marker("m_tool_waited")
        ids = [run.ask("question %d" % i) for i in range(3)]
        run.wait_for(lambda: len(run.side_calls()) == 2)
        time.sleep(1.0)
        assert len(run.side_calls()) == 2
        run.gate("g_side")
        run.wait_for(lambda: all(run.reply(nid) for nid in ids))
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert len(run.side_calls()) == 3 and run.record()["side_asks"] == 3
    finally:
        run.cleanup()


def test_the_run_waits_for_a_running_side_call(tmp_path):
    run = side_run(tmp_path, "gate")
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_side")
        open_agent_gates(run)
        run.marker("m_result1")
        time.sleep(1.0)
        assert run.p.poll() is None
        run.gate("g_side")
        assert run.wait() == 0, run.stderr
        assert run.reply(nid)["via"] == "side"
        assert run.record()["num_turns"] == 1
    finally:
        run.cleanup()


def record_now(run):
    """The record while the driver still runs; None before there is one."""
    try:
        return json.loads(run.raw.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def test_the_finished_record_is_written_before_the_hold(tmp_path):
    run = side_run(tmp_path, "gate")
    try:
        run.marker("m_tool_waited")
        run.ask()
        run.marker("m_side")
        open_agent_gates(run)
        run.wait_for(lambda: record_now(run))         # a kill now loses nothing
        early = record_now(run)
        assert early["result"] == "answer turn 1" and early["is_error"] is False
        assert early["side_hold"] is True and "side_asks" not in early
        assert run.p.poll() is None
        run.gate("g_side")
        assert run.wait() == 0, run.stderr
        rec = run.record()
        assert rec["side_asks"] == 1 and "side_hold" not in rec
        assert rec["usage"]["input_tokens"] == early["usage"]["input_tokens"] + 50
    finally:
        run.cleanup()


def test_a_new_turn_takes_the_early_record_back(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    d.spawned = True
    step(d, replay("p"), DONE)
    d.side_running["ask"] = {}
    d._hold_record(d._side_left())
    raw = pathlib.Path(d.raw_path)
    assert json.loads(raw.read_text(encoding="utf-8"))["side_hold"] is True
    notes.queue_note(d.inbox, RUN_ID, "more")
    step(d)
    with monkeypatch.context() as m:                  # a reader has the file open (Windows)
        m.setattr(d, "_write_raw", mock.Mock(side_effect=PermissionError))
        d._hold_record(d._side_left())
    d._hold_record(d._side_left())                    # so the next pass tries again
    assert raw.read_text(encoding="utf-8") == ""      # a crash now is a crash
    d.interrupted = {0}                               # a cut turn is no finished answer
    d.unacked.clear()
    d.turn_in_flight = False
    d._hold_record(d._side_left())
    assert "side_hold" not in json.loads(raw.read_text(encoding="utf-8"))


def test_a_side_call_lost_in_the_hold_keeps_the_mark(tmp_path):
    # `timeout` of a current Git for Windows kills the children first and the driver last:
    # it sees its side call die, ends the run by itself and must still say what it knew.
    run = side_run(tmp_path, "gate_fail")
    try:
        run.marker("m_tool_waited")
        run.ask()
        run.marker("m_side")
        open_agent_gates(run)
        run.wait_for(lambda: record_now(run))
        run.gate("g_side")
        assert run.wait() == 0, run.stderr
        rec = run.record()
        assert rec["side_hold"] is True and rec["is_error"] is False
    finally:
        run.cleanup()


def test_a_result_read_in_the_middle_of_a_pass_waits_for_the_next_one(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    d.spawned = d.turn_in_flight = True
    d.side_running["ask"] = {}
    d._apply_results()                                # nothing yet
    read_stdout(d, replay("p"), DONE)                 # the reader is quicker than the loop
    d._hold_record(d._side_left())
    d._process_echoes()                               # the next pass
    d._apply_results()
    d._hold_record(d._side_left())
    rec = json.loads(pathlib.Path(d.raw_path).read_text(encoding="utf-8"))
    assert rec["side_hold"] is True and rec["is_error"] is False


@POSIX_ONLY
def test_sigterm_during_the_hold_keeps_the_finished_record(tmp_path):
    run = side_run(tmp_path, "hang")
    try:
        run.marker("m_tool_waited")
        run.ask()
        run.marker("m_side")
        open_agent_gates(run)
        run.wait_for(lambda: record_now(run))
        run.p.terminate()
        assert run.wait() == 143
        rec = run.record()
        assert rec["side_hold"] is True and rec["is_error"] is False
    finally:
        run.cleanup()


def test_a_side_call_that_fails_after_the_result_leaves_the_answer_alone(tmp_path):
    run = side_run(tmp_path, "gate_fail")
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_side")
        open_agent_gates(run)
        run.marker("m_result1")
        time.sleep(1.0)                               # the driver has read the result too
        run.gate("g_side")
        assert run.wait() == 0, run.stderr
        rec = run.record()                            # a forwarded ask would be turn two,
        assert rec["result"] == "answer turn 1"       # and its reply the run's result
        assert rec["num_turns"] == 1
        assert run.files(notes.NEW) == [nid + ".json"]
        assert run.trail(nid) == [("queued", None), ("queued", "side")]
        assert len(run.received()) == 1
    finally:
        run.cleanup()


def test_ask_left_after_claude_died_is_answered_from_the_dead_session(tmp_path):
    run = side_run(tmp_path, "gate", mode="crash_mid_turn2",
                   env_extra={"QWEN_SIDE_ASK_MAX": "1"})
    try:
        run.marker("m_tool_waited")
        first, left = run.ask("first"), run.ask("left in the queue")
        run.marker("m_side")
        open_agent_gates(run)
        run.marker("m_result1")
        run.queue("start turn two")                   # and claude dies on it
        run.marker("m_crash2_pre")
        agent_gone(run)
        assert len(run.side_calls()) == 1             # the second ask has not started
        run.gate("g_side")
        assert run.wait() == 1
        assert run.reply(first)["via"] == run.reply(left)["via"] == "side"
        assert run.files(notes.NEW) == []
        assert run.record()["side_asks"] == 2
    finally:
        run.cleanup()


def test_an_ask_that_fails_after_claude_died_stays_in_new(tmp_path):
    run = side_run(tmp_path, "gate_fail", mode="crash_before_result", defer=True, start=False)
    try:
        nid = run.ask()
        run.launch()
        run.marker("m_side")
        agent_gone(run)
        run.gate("g_side")
        assert run.wait() == 1
        assert run.files(notes.NEW) == [nid + ".json"]
        assert run.trail(nid) == [("queued", None), ("queued", "side")]    # never deferred
        assert len(run.side_calls()) == 1             # and not retried by this driver
    finally:
        run.cleanup()


def test_side_asks_never_count_against_the_note_cap(tmp_path):
    run = side_run(tmp_path, cap=1)
    try:
        run.marker("m_tool_waited")
        asks = [run.ask(), run.ask()]
        run.wait_for(lambda: all(run.reply(nid) for nid in asks))
        steer = run.queue()
        run.marker("m_note_got")
        late = run.ask()                              # the budget is spent by now
        run.wait_for(lambda: run.reply(late))
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.record()["note_ids"] == [steer]
        assert run.files(notes.UNDELIVERED) == []
    finally:
        run.cleanup()


def test_a_fallback_past_the_note_cap_is_undelivered(tmp_path):
    run = side_run(tmp_path, "fail", cap=0)
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        run.wait_for(lambda: run.files(notes.UNDELIVERED) == [nid + ".json"])
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.trail(nid)[-1] == ("undelivered", "cap")
        assert len(run.received()) == 1
    finally:
        run.cleanup()


def test_an_ask_already_answered_counts_as_answered(tmp_path):
    run = side_run(tmp_path, start=False)
    try:
        nid = run.ask()
        assert msgdir.publish_reply(run.msg, nid, "the first answer")
        run.launch()
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.reply(nid)["text"] == "the first answer"
        assert run.trail(nid)[-1] == ("delivered", "side")
        assert len(run.received()) == 1
    finally:
        run.cleanup()


def test_a_reply_that_cannot_be_published_falls_back(tmp_path):
    run = side_run(tmp_path, start=False)
    try:
        os.rmdir(os.path.join(run.msg, msgdir.REPLIES_DIR))
        run.launch()
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_note_got")
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert run.trail(nid)[-1] == ("delivered", "side_ask_failed: reply not published")
    finally:
        run.cleanup()


def side_driver(tmp_path, monkeypatch, defer=False):
    """An in-process Driver with the side lane on and a claude that looks alive; no
    threads, so a test steps it by hand."""
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-config"))
    for name in ("QWEN_SIDE_ASK", "QWEN_SIDE_ASK_TIMEOUT", "QWEN_SIDE_ASK_MAX",
                 "QWEN_STEER_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    notes.init_inbox(str(tmp_path / "inbox"))
    msgdir.init_msgdir(str(tmp_path / "msg"))
    d = stream_driver.Driver(tmp_path / "inbox", "p", tmp_path / "raw", defer_on_end=defer,
                             msg_dir=tmp_path / "msg")
    d.proc = types.SimpleNamespace(poll=lambda: None)
    d.claude_argv = ["claude", "-p"]
    return d


def test_defer_on_end_never_defers_an_ask(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch, defer=True)
    ask = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    note = notes.queue_note(d.inbox, RUN_ID, "steer")
    d._finalize_notes()
    assert [(r["id"], r["state"]) for r in notes.read_log(d.inbox)] == [
        (ask, "queued"), (note, "queued"), (note, "deferred")]
    assert notes.pending_count(d.inbox) == 2


def test_side_calls_use_the_resume_id_before_init(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    assert d._side_session() is None
    d.claude_argv = ["claude", "-p", "--resume", "earlier"]
    assert d._side_session() == "earlier"
    d.session_id = "live"
    assert d._side_session() == "live"


def test_an_ask_that_never_gets_a_session_goes_to_the_agent(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    d._forward_pass()
    assert d.wqueue.empty() and d._state()["new"]     # it waits, and holds stdin open
    d.side_timeout = 0
    time.sleep(0.05)
    d._forward_pass()
    assert d.wqueue.get_nowait()[0] == nid
    assert d.pending[nid]["reason"] == "side_ask_failed: no session yet"


def test_an_answered_ask_that_cannot_be_moved_does_not_hold_the_run(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    d._forward_pass()
    entry = d.side_queue.popleft()
    monkeypatch.setattr(notes, "move_note", lambda *_a, **_k: False)
    d._settle_side(entry, {"text": "far", "usage": {}}, None)
    assert msgdir.read_reply(d.msg_dir, nid)["text"] == "far"
    assert notes.pending_count(d.inbox) == 1 and not d._state()["new"]


@pytest.mark.parametrize("name, raw, attr, want", [
    ("QWEN_SIDE_ASK_TIMEOUT", "7.5", "side_timeout", 7.5),
    ("QWEN_SIDE_ASK_TIMEOUT", "soon", "side_timeout", 120.0),
    ("QWEN_SIDE_ASK_TIMEOUT", "-1", "side_timeout", 120.0),
    ("QWEN_SIDE_ASK_TIMEOUT", "nan", "side_timeout", 120.0),
    ("QWEN_SIDE_ASK_TIMEOUT", "inf", "side_timeout", 120.0),
    ("QWEN_SIDE_ASK_MAX", "4", "side_max", 4),
    ("QWEN_SIDE_ASK_MAX", "0", "side_max", 1),
    ("QWEN_SIDE_ASK_MAX", "many", "side_max", 2),
    ("QWEN_STEER_TIMEOUT", "2.5", "steer_timeout", 2.5),
    ("QWEN_STEER_TIMEOUT", "soon", "steer_timeout", 15.0),
])
def test_side_settings(tmp_path, monkeypatch, name, raw, attr, want):
    side_driver(tmp_path, monkeypatch)                # clears the environment
    monkeypatch.setenv(name, raw)
    d = stream_driver.Driver(tmp_path / "inbox", "p", tmp_path / "raw")
    assert getattr(d, attr) == want


def test_merge_results_adds_side_usage():
    results = [{"type": "result", "usage": {"input_tokens": 1, "nested": {"a": 1}}}]
    rec = stream_driver.merge_results(results, 0, [], side_asks=1,
                                      side_usage={"input_tokens": 50, "output_tokens": 5})
    assert rec["usage"] == {"input_tokens": 51, "output_tokens": 5, "nested": {"a": 1}}
    assert rec["side_asks"] == 1
    assert "side_asks" not in stream_driver.merge_results(results, 0, [])


# ---------------------------------------------------------------- a finished agent waits once

def assert_left_in_new(run, asks):
    """Every ask is untouched in new/ (at most a side call was started for it), nothing
    of it reached the agent, and no side process survived the driver."""
    assert run.files(notes.NEW) == sorted(nid + ".json" for nid in asks)
    for nid in asks:
        assert run.trail(nid) in ([("queued", None)], [("queued", None), ("queued", "side")])
        assert run.reply(nid) is None
    assert all("Question from main" not in m["message"]["content"] for m in run.received())
    for call in run.side_calls():
        run.wait_for(lambda pid=call["pid"]: not notes.pid_alive(pid))


def test_side_asks_hold_a_finished_run_for_one_timeout_in_total(tmp_path):
    run = side_run(tmp_path, "gate", defer=True, poll="100",
                   env_extra={"QWEN_SIDE_ASK_TIMEOUT": "8"}, start=False)
    try:
        asks = [run.ask("before")]
        run.launch()
        run.marker("m_side")
        open_agent_gates(run)
        run.marker("m_result1")
        t0 = time.monotonic()
        asks += [run.ask("after %d" % i) for i in range(7)]    # two at a time: 32 s of calls
        assert run.wait(timeout=60) == 0, run.stderr
        assert time.monotonic() - t0 < 24
        rec = run.record()
        assert rec["result"] == "answer turn 1" and rec["num_turns"] == 1
        assert rec["is_error"] is False and set(rec) == RECORD_KEYS
        assert_left_in_new(run, asks)
    finally:
        run.cleanup()


def test_side_asks_hold_a_dead_agents_run_for_one_timeout_in_total(tmp_path):
    run = side_run(tmp_path, "gate", mode="crash_before_result", defer=True,
                   env_extra={"QWEN_SIDE_ASK_TIMEOUT": "6"}, start=False)
    try:
        asks = [run.ask("before")]
        run.launch()
        run.marker("m_side")
        agent_gone(run)
        t0 = time.monotonic()
        asks += [run.ask("after %d" % i) for i in range(9)]    # 30 s of calls
        assert run.wait(timeout=60) == 1
        assert time.monotonic() - t0 < 24
        assert_left_in_new(run, asks)
    finally:
        run.cleanup()


def test_an_ask_queued_after_the_result_is_answered_inside_the_bound(tmp_path):
    run = side_run(tmp_path, "gate")
    try:
        run.marker("m_tool_waited")
        first = run.ask("before")
        run.marker("m_side")
        open_agent_gates(run)
        run.marker("m_result1")
        late = run.ask("after")
        run.wait_for(lambda: len(run.side_calls()) == 2)
        run.gate("g_side")
        assert run.wait() == 0, run.stderr
        assert run.reply(first)["via"] == run.reply(late)["via"] == "side"
        assert run.files(notes.NEW) == []
        assert run.record()["side_asks"] == 2
    finally:
        run.cleanup()


def test_the_hold_clock_runs_only_while_the_agent_is_idle(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(stream_driver.time, "monotonic", lambda: now[0])
    assert d._side_left() is None                     # the prompt's turn is in flight
    d.turn_in_flight = False
    assert d._side_left() == 120
    now[0] += 50
    assert d._side_left() == 70
    d.pending["n"] = {}                               # a note on its way: a new turn
    assert d._side_left() is None
    d.pending.clear()
    assert d._side_left() == 120


def test_a_note_that_waits_when_the_hold_ends_is_still_seen(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    assert not d._note_waiting()
    note = notes.queue_note(d.inbox, RUN_ID, "steer")
    assert d._note_waiting()
    d.seen_ids.add(note)
    assert not d._note_waiting()


@pytest.mark.parametrize("grace", [0, 0.2])
def test_closing_does_not_reset_the_hold_clock(tmp_path, monkeypatch, grace):
    d = side_driver(tmp_path, monkeypatch)
    d.claude_argv = [str(tmp_path / "no-such-claude")]
    d.session_id = "live"
    d.grace = grace
    d.turn_in_flight = False
    d.side_idle_since = since = time.monotonic() - 100      # of 120
    d._machine()                                      # nothing waits: it decides to close
    assert d.side_idle_since == since
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")    # claude still exits
    d.side_timeout = 50                               # ... and the hold is used up
    d._finish_side()
    assert [r["state"] for r in notes.read_log(d.inbox)] == ["queued"]
    assert [i for _path, i in notes.list_new(d.inbox)] == [nid]


def test_steady_asks_with_grace_cannot_hold_a_finished_run(tmp_path):
    run = side_run(tmp_path, defer=True, env_extra={"QWEN_SIDE_ASK_TIMEOUT": "4",
                                                    "QWEN_NOTE_GRACE": "1"})
    try:
        open_agent_gates(run)
        run.marker("m_result1")
        t0 = time.monotonic()
        while run.p.poll() is None and time.monotonic() - t0 < 30:
            run.ask()
            time.sleep(0.2)
        assert run.p.poll() is not None, "the asks held the run open"
        assert run.wait() == 0, run.stderr
        assert run.record()["result"] == "answer turn 1"
    finally:
        run.cleanup()


def test_a_grace_longer_than_the_hold_is_no_give_up(tmp_path, monkeypatch, capsys):
    d = side_driver(tmp_path, monkeypatch)
    d.turn_in_flight = False
    d.side_idle_since = time.monotonic() - 1000
    d._machine()
    d._finish_side()
    assert not d.side_stopped and capsys.readouterr().err == ""


def test_a_side_thread_that_cannot_start_costs_only_the_side_answer(tmp_path):
    run = side_run(tmp_path, start=False)
    run.argv[1:2] = ["-c", (
        "import sys; sys.path.insert(0, %r)\n"
        "from lib import stream_driver as sd\n"
        "real = sd.threading.Thread.start\n"
        "def start(self):\n"
        "    if self._target.__name__ == '_side_worker':\n"
        "        raise RuntimeError(\"can't start new thread\")\n"
        "    real(self)\n"
        "sd.threading.Thread.start = start\n"
        "sys.exit(sd.main())\n" % str(DRIVER.parents[1]))]
    try:
        run.launch()
        run.marker("m_tool_waited")
        nid = run.ask()
        run.marker("m_note_got")
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        assert "Traceback" not in run.stderr
        assert run.trail(nid)[-1] == ("delivered", "side_ask_failed: cannot start")
        assert run.record()["result"] == "answer turn 1"
    finally:
        run.cleanup()


def test_an_error_in_a_side_step_fails_only_that_ask(tmp_path, monkeypatch, capsys):
    d = side_driver(tmp_path, monkeypatch)
    d.session_id = "live"

    def boom(*_a, **_k):
        raise KeyError("boom")

    monkeypatch.setattr(side_ask, "side_prompt", boom)
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    d._forward_pass()                                 # the start step
    assert d.pending[nid]["reason"] == "side_ask_failed: internal error"
    assert d.side_running == {}

    late = notes.queue_note(d.inbox, RUN_ID, "and now?", kind="ask")
    d.session_id = None
    d._forward_pass()
    entry = d.side_queue.popleft()
    d.side_running[late] = entry
    d.side_done.append((late, {"text": "far", "usage": {}}, None))
    monkeypatch.setattr(d, "_move_delivered", boom)
    d._side_pass()                                    # the settle step, after publishing
    assert late in d.side_answered and late not in d.pending
    assert msgdir.read_reply(d.msg_dir, late)["text"] == "far"

    both = {"id": "x", "body": {}, "path": "", "since": 0}
    monkeypatch.setattr(d, "_fail_side", boom)
    d.side_running["x"] = both
    d.side_done.append(("x", None, "exit 1"))
    d._side_pass()                                    # even the failure path failing
    assert "x" in d.side_given_up
    assert "KeyError" in capsys.readouterr().err


@pytest.mark.parametrize("reason", ["timeout", "exit 1"])
@pytest.mark.parametrize("change, forwarded", [
    (lambda d: d.pending.update(n={}), True),         # a note went out in the same pass
    (lambda d: d.unacked.update(n={}), True),
    (lambda d: setattr(d, "turn_in_flight", True), True),
    (lambda d: (setattr(d, "turn_in_flight", True), d.results.append({})), False),
    (lambda d: None, False),
], ids=["pending", "unacked", "in_flight", "result_just_read", "idle"])
def test_idleness_is_judged_when_the_ask_fails(tmp_path, monkeypatch, change, forwarded, reason):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    d._forward_pass()
    d.turn_in_flight = False
    d._side_left()                                    # the top of the loop saw it idle
    change(d)
    d._settle_side(d.side_queue.popleft(), None, reason)
    assert (nid in d.pending) is forwarded
    assert (nid in d.side_given_up) is not forwarded


@pytest.mark.parametrize("idle", [False, True])
def test_a_timed_out_side_call_restarts_no_finished_agent(tmp_path, monkeypatch, idle):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    d._forward_pass()
    d.turn_in_flight = not idle
    d._side_left()
    d._settle_side(d.side_queue.popleft(), None, "timeout")
    assert d.wqueue.empty() is idle
    assert notes.pending_count(d.inbox) == 1
    if idle:
        assert not d._state()["new"]                  # given up: it holds nothing open
    else:
        assert d.pending[nid]["reason"] == "side_ask_failed: timeout"


# ---------------------------------------------------------------- locked files, arrival order

def read_stdout(d, *events):
    """Hand the driver these events as claude's whole stdout, in this order."""
    d.proc.stdout = [json.dumps(e).encode("utf-8") + b"\n" for e in events]
    d._reader_loop()
    d.eof_seen = False                                # more may follow


def replay(content):
    return {"type": "user", "isReplay": True, "message": {"role": "user", "content": content}}


def forward_and_write(d):
    """One forward pass, then what the writer thread does with each line it queued."""
    d._forward_pass()
    while not d.wqueue.empty():
        note_id, _line = d.wqueue.get_nowait()
        if note_id is not None:
            d.unacked[note_id] = d.pending.pop(note_id)
            d.turn_in_flight = True


def test_a_note_that_cannot_be_read_yet_waits_for_the_next_pass(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "steer")
    real, failures = notes.load_note, [2]

    def locked(path):
        if failures[0]:
            failures[0] -= 1
            try:
                raise PermissionError(13, "in use")
            except OSError as e:
                raise notes.NotesError("cannot read note") from e
        return real(path)

    monkeypatch.setattr(notes, "load_note", locked)
    d._forward_pass()
    d._forward_pass()
    assert notes.pending_count(d.inbox) == 1 and not d.pending
    d._forward_pass()
    assert list(d.pending) == [nid]

    never = notes.queue_note(d.inbox, RUN_ID, "unreadable")
    failures[0] = 1000
    for _ in range(stream_driver.NOTE_READ_TRIES - 1):
        d._forward_pass()
        assert never not in d.seen_ids
    d._forward_pass()                                 # it stays unreadable: today's sweep
    assert notes.latest_states(d.inbox)[0][never]["reason"] == "invalid_note"
    failures[0] = 0
    bad = pathlib.Path(d.inbox, notes.NEW, "1700000000000000001-deadbe.json")
    bad.write_bytes(b"{oops")
    d._forward_pass()                                 # malformed content: swept at once
    assert notes.latest_states(d.inbox)[0][bad.stem]["reason"] == "invalid_note"


def test_a_result_never_ends_the_turn_whose_echo_came_after_it(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    notes.queue_note(d.inbox, RUN_ID, "steer")
    forward_and_write(d)
    (entry,) = d.unacked.values()
    # turn 1's result, then the note opens turn 2: both unread when the main loop wakes
    read_stdout(d, replay("p"), {"type": "result"}, replay(entry["content"]))
    d._process_echoes()
    d._apply_results()
    assert not d.unacked and d.turn_in_flight, "turn 2 is running"
    read_stdout(d, {"type": "result"})
    d._process_echoes()
    d._apply_results()
    assert not d.turn_in_flight


def test_a_result_waits_for_an_echo_the_writer_has_not_booked_yet(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "steer")
    d._forward_pass()                                 # written, but still in `pending`
    read_stdout(d, replay("p"), replay(d.pending[nid]["content"]), {"type": "result"})
    d._process_echoes()
    d._apply_results()
    d.unacked[nid] = d.pending.pop(nid)               # now the writer books it
    d._process_echoes()
    d._apply_results()
    assert not d.unacked and not d.turn_in_flight


def test_an_outcome_without_a_running_side_call_is_skipped(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    d.side_done.append(("gone", None, "exit 1"))
    d._side_pass()
    assert d.side_done == [] and "gone" not in d.side_given_up


# ---------------------------------------------------------------- steer now

CUT = {"type": "result", "subtype": "error_during_execution", "is_error": True}
DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "done"}


def interrupt_of(nid):
    return {"type": "control_request", "request_id": "steer-" + nid,
            "request": {"subtype": "interrupt"}}


def ack(nid, error=None):
    response = {"subtype": "error" if error else "success", "request_id": "steer-" + nid}
    return {"type": "control_response",
            "response": dict(response, error=error) if error else response}


def tool_event(name, parent=None):
    return {"type": "assistant", "parent_tool_use_id": parent,
            "message": {"content": [{"type": "tool_use", "name": name, "input": {"x": 1}}]}}


def delivered_line(run_or_inbox, nid):
    inbox = getattr(run_or_inbox, "inbox", run_or_inbox)
    line, = [r for r in notes.read_log(str(inbox))
             if r["id"] == nid and r["state"] == "delivered"]
    return line


def text_of(line):
    return line["message"]["content"]


def test_urgent_note_interrupts_then_delivers(tmp_path):
    run = Run(tmp_path, poll="0.2", activity=True)
    try:
        run.marker("m_tool_waited")
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 0, run.stderr            # g_tool is never opened
        prompt, request, note = run.received()
        assert text_of(prompt) == "fix the bug"
        assert request == interrupt_of(nid)
        assert text_of(note).startswith("[Urgent note from main at ")
        assert text_of(note).endswith("\nstop that")
        rec = run.record()
        assert (rec["result"], rec["is_error"], rec["subtype"]) == (
            "answer turn 2", False, "success")
        assert rec["num_turns"] == 2 and rec["usage"]["input_tokens"] == 207
        assert rec["note_ids"] == [nid]
        assert set(rec) == RECORD_KEYS
        assert run.trail(nid) == [("queued", None), ("delivered", None)]
        want = {"urgent": True, "interrupted": True, "tool": "Bash"}
        assert want.items() <= delivered_line(run, nid).items()
        raw = (tmp_path / "activity.jsonl").read_text(encoding="utf-8")
        event, = [json.loads(ln) for ln in raw.splitlines()]
        assert 0 < event.pop("stopped_t") <= event.pop("t")
        assert event == dict(want, ev="note", id=nid, len=9, **{"from": "main"})
        assert "stop that" not in raw + (run.inbox / notes.LOG_FILE).read_text("utf-8")
    finally:
        run.cleanup()


@pytest.mark.parametrize("how, why", [("error", "nope"), ("ignore", "no response in 1 s")])
def test_refused_or_silent_interrupt_delivers_an_ordinary_note(tmp_path, how, why):
    # poll 100 s and the note there from the start: only the steer's own deadline can
    # wake the driver in time
    run = Run(tmp_path, poll="100", activity=True, start=False,
              env_extra={"FAKE_INTERRUPT": how,
                         "QWEN_STEER_TIMEOUT": "1" if how == "ignore" else "15"})
    try:
        nid = run.queue("stop that", urgent=True)
        run.launch()
        run.marker("m_note_got")
        open_agent_gates(run)
        assert run.wait() == 0, run.stderr
        _prompt, request, note = run.received()
        assert request == interrupt_of(nid)
        assert text_of(note).startswith("[Note from main at ")
        line = delivered_line(run, nid)
        assert line["reason"] == "steer_interrupt_failed: " + why
        assert line["urgent"] is True and line["interrupted"] is False
        event = json.loads((tmp_path / "activity.jsonl").read_text(encoding="utf-8"))
        assert event["steer_failed"] == why and event["interrupted"] is False
        assert run.record()["result"] == "answer turn 1"
        assert run.record()["is_error"] is False
    finally:
        run.cleanup()


def test_turn_that_ends_by_itself_keeps_its_answer(tmp_path):
    run = Run(tmp_path, poll="0.2", env_extra={"FAKE_INTERRUPT": "natural"})
    try:
        run.marker("m_tool_waited")
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 0, run.stderr
        assert text_of(run.received()[-1]).startswith("[Note from main at ")
        line = delivered_line(run, nid)
        assert line["interrupted"] is False and "reason" not in line
        rec = run.record()
        assert {"tool_name": "Read", "turn": 1} in rec["permission_denials"]
        assert rec["usage"]["input_tokens"] == 300 and rec["is_error"] is False
    finally:
        run.cleanup()


def test_two_urgent_notes_go_in_order(tmp_path):
    run = Run(tmp_path, poll="0.2", start=False)
    try:
        first, second = run.queue("one", urgent=True), run.queue("two", urgent=True)
        run.launch()
        assert run.wait() == 0, run.stderr
        got = run.received()[1:]
        # the second may find the agent idle, and then needs no interrupt of its own
        shape = [m.get("request_id") or text_of(m).splitlines()[-1] for m in got]
        assert shape in (["steer-" + first, "one", "two"],
                         ["steer-" + first, "one", "steer-" + second, "two"])
        assert run.files(notes.DELIVERED) == sorted([first + ".json", second + ".json"])
        assert run.record()["note_ids"] == [first, second]
        assert run.record()["is_error"] is False
    finally:
        run.cleanup()


def test_urgent_note_goes_before_waiting_ordinary_notes(tmp_path):
    run = Run(tmp_path, poll="0.2", start=False)
    try:
        calm, urgent = run.queue("calm"), run.queue("now", urgent=True)
        run.launch()
        assert run.wait() == 0, run.stderr
        assert [text_of(m).splitlines()[-1] for m in run.received()
                if m["type"] == "user"] == ["fix the bug", "now", "calm"]
        assert run.record()["note_ids"] == [urgent, calm]
    finally:
        run.cleanup()


def users(run):
    """The last line of each user message the fake got, in order."""
    return [text_of(m).splitlines()[-1] for m in run.received() if m["type"] == "user"]


@pytest.mark.parametrize("calm", [["one"], ["one", "two\nlines", "three"]])
def test_a_steer_is_not_stuck_behind_unread_notes(tmp_path, calm):
    # the cut makes claude open a turn with the unread notes: the fake goes back to work
    run = Run(tmp_path, poll="0.2")
    try:
        run.marker("m_tool_waited")
        ids = [run.queue(text) for text in calm]
        run.wait_for(lambda: len(run.received()) == 1 + len(calm))
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 0, run.stderr            # g_note_tool is never opened
        assert users(run) == ["fix the bug"] + [t.splitlines()[-1] for t in calm] + ["stop that"]
        requests = [m["request_id"] for m in run.received() if m["type"] == "control_request"]
        assert requests == ["steer-" + nid, "steer-%s-2" % nid]
        assert text_of(run.received()[-1]).startswith("[Urgent note from main at ")
        rec = run.record()
        assert rec["note_ids"] == ids + [nid] and rec["is_error"] is False
        assert rec["result"] == "answer turn 3"
        for one in ids:
            assert run.trail(one) == [("queued", None), ("delivered", None)]
        want = {"urgent": True, "interrupted": True, "tool": "Bash"}
        assert want.items() <= delivered_line(run, nid).items()
        assert "mismatch" not in run.stderr
    finally:
        run.cleanup()


def test_two_notes_in_one_echo_end_the_run_by_itself(tmp_path):
    run = Run(tmp_path, poll="0.2")
    try:
        run.gate("g_tool")
        run.marker("m_pre_result1")                   # the final text is being written
        ids = [run.queue("one"), run.queue("two")]
        run.wait_for(lambda: len(run.received()) == 3)
        run.gate("g_result1")
        assert run.wait() == 0, run.stderr
        rec = run.record()
        assert rec["note_ids"] == ids and rec["is_error"] is False
        assert (rec["num_turns"], rec["result"]) == (2, "answer turn 2")
        for one in ids:
            assert run.trail(one) == [("queued", None), ("delivered", None)]
        assert "mismatch" not in run.stderr
    finally:
        run.cleanup()


def test_a_steer_lands_before_the_agents_first_output(tmp_path):
    run = Run(tmp_path, mode="slow_first", poll="0.2")
    try:
        run.marker("m_prompt_got")
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 0, run.stderr            # g_first is never opened
        assert not (run.marker_dir / "m_tool1").exists()
        assert text_of(run.received()[-1]).startswith("[Urgent note from main at ")
        assert delivered_line(run, nid)["interrupted"] is True
        rec = run.record()
        assert rec["note_ids"] == [nid] and rec["result"] == "answer turn 2"
        assert "mismatch" not in run.stderr
    finally:
        run.cleanup()


def test_only_an_interrupted_result_is_an_error_record(tmp_path):
    run = Run(tmp_path, poll="0.2", defer=True, env_extra={"FAKE_INTERRUPT": "exit"})
    try:
        run.marker("m_tool_waited")
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 1, run.stderr
        rec = run.record()
        assert rec["is_error"] is True and rec["subtype"] == "error_during_turn"
        # the dying claude may or may not have been handed the note
        assert run.trail(nid)[-1] in [("deferred", None), ("undelivered", "crashed")]
    finally:
        run.cleanup()


@POSIX_ONLY
def test_sigterm_during_a_steer_leaves_the_note_undelivered(tmp_path):
    run = Run(tmp_path, poll="0.2", defer=True, env_extra={"FAKE_INTERRUPT": "ignore"})
    try:
        run.marker("m_tool_waited")
        nid = run.queue("stop that", urgent=True)
        run.marker("m_interrupt")
        run.p.terminate()
        assert run.wait() == 143
        assert run.trail(nid)[-1] == ("deferred", None)
        assert run.files(notes.NEW) == [nid + ".json"]
    finally:
        run.cleanup()


def test_merge_results_skips_interrupted_errors_but_sums_usage():
    cut = dict(CUT, num_turns=3, usage={"input_tokens": 7}, total_cost_usd=0.01)
    ok = dict(DONE, num_turns=1, usage={"input_tokens": 100}, total_cost_usd=0.02)
    rec = stream_driver.merge_results([cut, ok], 1, ["n"], interrupted={0})
    assert (rec["is_error"], rec["subtype"], rec["result"]) == (False, "success", "done")
    assert rec["usage"] == {"input_tokens": 107} and rec["num_turns"] == 4
    # an error that was not ours still counts, and nothing but a cut turn is an error
    assert stream_driver.merge_results([cut, ok], 1, ["n"])["is_error"] is True
    assert stream_driver.merge_results([cut], 0, [], interrupted={0})["is_error"] is True
    # cut last: the earlier answer, with everything spent
    rec = stream_driver.merge_results([ok, dict(cut, total_cost_usd=0.05)], 0, [],
                                      interrupted={1})
    assert rec["result"] == "done" and rec["total_cost_usd"] == 0.05


def step(d, *events):
    """One round of the main loop: `events` arrive, the driver reacts, and the writer
    writes. Returns the parsed lines it wrote."""
    read_stdout(d, *events)
    d._process_echoes()
    d._apply_results()
    d._advance_steer()
    d._repeat_notes()
    d._forward_pass()
    lines = []
    while not d.wqueue.empty():
        note_id, line = d.wqueue.get_nowait()
        lines.append(json.loads(line))
        if note_id is not None:
            d.unacked[note_id] = d.pending.pop(note_id)
            d.turn_in_flight = True
    return lines


def urgent(d, text="stop that"):
    return notes.queue_note(d.inbox, RUN_ID, text, urgent=True)


def test_urgent_note_between_turns_sends_no_interrupt(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"), DONE)
    assert not d.turn_in_flight
    nid = urgent(d)
    note, = step(d)
    assert text_of(note).startswith("[Note from main at ") and d.steer is None
    step(d, replay(text_of(note)))
    line = delivered_line(d, nid)
    assert line["urgent"] is True and line["interrupted"] is False
    assert "tool" not in line and "reason" not in line


INIT = {"type": "system", "subtype": "init", "session_id": "s"}


def test_no_interrupt_before_the_session_started(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = urgent(d)
    assert step(d) == [] and d.steer is None
    assert step(d, INIT) == [interrupt_of(nid)]       # the echo comes much later
    note, = step(d, ack(nid), replay("p"), CUT)
    assert text_of(note).startswith("[Urgent note") and d.acked_ids == []
    step(d, INIT, replay(text_of(note)), DONE)
    assert d.acked_ids == [nid] and closes(d)


def merged(*lines):
    """One echo for several messages, as claude joins them."""
    return replay("\n".join(text_of(m) for m in lines))


@pytest.mark.parametrize("steered", [False, True])
def test_one_echo_acknowledges_every_note_it_holds(tmp_path, monkeypatch, steered):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    d.steered = steered
    ids = [notes.queue_note(d.inbox, RUN_ID, text)
           for text in ("one", "one\ntwo\n", "one\ntwo", "last")]
    lines = step(d)
    step(d, DONE, INIT, merged(*lines[:3]))
    assert d.acked_ids == ids[:3] and list(d.unacked) == ids[3:]
    step(d, DONE, INIT, replay(text_of(lines[3])), DONE)
    assert d.acked_ids == ids and closes(d)
    assert record_of(d)["result"] == "done"


def test_a_merged_echo_waits_for_the_note_the_writer_still_holds(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    first = notes.queue_note(d.inbox, RUN_ID, "one")
    one, = step(d)
    second = notes.queue_note(d.inbox, RUN_ID, "two")
    d._forward_pass()                                 # written, not booked yet
    read_stdout(d, DONE, INIT, replay("%s\n%s" % (text_of(one), d.pending[second]["content"])),
                DONE)
    d._process_echoes()
    d._apply_results()
    assert d.acked_ids == []
    step(d)                                           # the writer books it
    step(d)
    assert d.acked_ids == [first, second] and closes(d)


def test_a_prompt_echo_that_holds_notes_acknowledges_them(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid = notes.queue_note(d.inbox, RUN_ID, "one")
    line, = step(d)
    step(d, INIT, replay("p\n" + text_of(line)), DONE)
    assert d.acked_ids == [nid] and closes(d)


def test_an_unread_note_during_a_steer_gets_its_turn_stopped_too(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, INIT, replay("p"))
    calm = notes.queue_note(d.inbox, RUN_ID, "calm")
    line, = step(d)
    nid = urgent(d)
    step(d, tool_event("Bash"))
    assert step(d, ack(nid), CUT) == []               # its turn is about to open
    second, = step(d, INIT)
    assert second == dict(interrupt_of(nid), request_id="steer-%s-2" % nid)
    assert step(d, ack(nid + "-2")) == []
    note, = step(d, replay(text_of(line)), CUT)
    assert text_of(note).startswith("[Urgent note") and d.acked_ids == [calm]
    now[0] += 100                                     # the model is slow, but at work
    assert step(d, INIT) == []
    now[0] += 100
    assert step(d) == []
    step(d, replay(text_of(note)), DONE)
    assert closes(d) and d.interrupts == {} and d.acked_ids == [calm, nid]
    assert delivered_line(d, nid)["tool"] == "Bash"
    assert record_of(d)["is_error"] is False


def test_a_turn_of_unread_notes_that_ends_by_itself_lets_the_steer_go(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, INIT, replay("p"))
    notes.queue_note(d.inbox, RUN_ID, "calm")
    line, = step(d)
    nid = urgent(d)
    step(d)
    note, = step(d, ack(nid), CUT, INIT, replay(text_of(line)), DONE)
    assert text_of(note).startswith("[Urgent note")   # something was stopped for it
    step(d, INIT, replay(text_of(note)), CUT)         # a real failure of the last turn
    assert record_of(d)["is_error"] is True


def test_notes_claude_never_opens_hold_the_steer_for_a_moment_only(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, INIT, replay("p"))
    notes.queue_note(d.inbox, RUN_ID, "calm")
    step(d)
    nid = urgent(d)
    step(d)
    assert step(d, ack(nid), CUT) == []
    now[0] += stream_driver.STEER_OPEN_WAIT + 0.1
    note, = step(d)
    assert text_of(note).startswith("[Urgent note") and d.steer is None


def test_a_steer_gives_up_after_a_few_interrupts(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, INIT, replay("p"))
    notes.queue_note(d.inbox, RUN_ID, "calm")
    step(d)
    nid = urgent(d)
    step(d)
    lines = step(d, ack(nid), CUT, INIT)
    for n in range(2, stream_driver.STEER_TRIES + 1): # turns that never echo the note
        assert [m.get("request_id") for m in lines] == ["steer-%s-%d" % (nid, n)]
        lines = step(d, ack("%s-%d" % (nid, n)), CUT, INIT)
    assert text_of(lines[0]).startswith("[Urgent note") and d.steer is None


def test_a_second_steer_need_not_wait_for_the_first_ones_echo(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, INIT, replay("p"))
    first = urgent(d, "one")
    step(d)
    one, = step(d, ack(first), CUT)
    second = urgent(d, "two")
    assert step(d) == []                              # its turn has not begun
    assert step(d, INIT) == [interrupt_of(second)]
    two, = step(d, ack(second), replay(text_of(one)), CUT)
    step(d, INIT, replay(text_of(two)), DONE)
    assert d.acked_ids == [first, second] and closes(d)
    assert [delivered_line(d, n)["interrupted"] for n in (first, second)] == [True, True]
    assert msgdir.main_count(d.msg_dir) == 2


def test_a_turn_that_just_ended_is_not_interrupted(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    urgent(d)
    read_stdout(d, replay("p"), DONE)                 # read, not applied yet
    d._forward_pass()
    assert d.steer is None and d.wqueue.empty()
    note, = step(d)
    assert note["type"] == "user"


def test_while_steering_nothing_else_goes_and_the_agent_is_busy(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    nid = urgent(d)
    assert step(d, tool_event("Bash")) == [interrupt_of(nid)]
    calm, second = notes.queue_note(d.inbox, RUN_ID, "calm"), urgent(d, "again")
    assert step(d) == []
    assert step(d, ack(nid)) == []                    # acknowledged, no result yet
    d.turn_in_flight = False                          # whatever the flag says:
    assert d._agent_busy() and d._side_left() is None
    assert not stream_driver.close_policy(dict(d._state(), new=False))
    d.turn_in_flight = True
    note, = step(d, CUT)
    assert text_of(note).startswith("[Urgent note")
    assert step(d) == []                              # the second waits for this turn
    assert step(d, replay(text_of(note))) == [interrupt_of(second)]
    assert calm not in d.seen_ids


def test_side_asks_run_during_a_steer_and_fall_back_after_it(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    nid = urgent(d)
    step(d)
    ask = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    assert step(d) == []
    assert [e["id"] for e in d.side_queue] == [ask]
    d.side_running[ask] = d.side_queue.popleft()
    d.side_done.append((ask, None, "exit 1"))
    assert step(d) == [] and ask not in d.pending     # failed, but the steer goes first
    assert d._state()["new"]
    note, fallback = step(d, ack(nid), CUT)
    assert text_of(note).endswith("stop that")
    assert text_of(fallback).endswith("how far?")
    assert d.unacked[ask]["reason"] == "side_ask_failed: exit 1"


@pytest.mark.parametrize("answer, header, reason", [
    ([], "[Note from", "no response in 15 s"),
    (["ack"], "[Note from", "no result in 15 s"),
    ([CUT], "[Urgent note", None),                    # the result itself proves the stop
], ids=["no_response", "no_result", "cut_without_response"])
def test_a_steer_ends_at_its_deadline(tmp_path, monkeypatch, answer, header, reason):
    d = side_driver(tmp_path, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(stream_driver.time, "monotonic", lambda: now[0])
    step(d, replay("p"))
    nid = urgent(d)
    step(d)
    now[0] += 10
    lines = step(d, *[ack(nid) if a == "ack" else a for a in answer])
    if reason:
        assert lines == []
        now[0] += 14 if answer else 4                 # the result gets its own 15 s
        assert step(d) == []
        now[0] += 2
        lines = step(d)
    note, = lines
    assert text_of(note).startswith(header)
    step(d, replay(text_of(note)))
    assert delivered_line(d, nid).get("reason") == (
        reason and "steer_interrupt_failed: " + reason)


def failed_steer(d, answer=()):
    """A steer that failed and went out as an ordinary note; returns (id, its line)."""
    step(d, replay("p"))
    nid = urgent(d)
    step(d)
    d.steer["deadline"] = 0
    note, = step(d, *[ack(nid, error) for error in answer])
    assert text_of(note).startswith("[Note from")
    return nid, text_of(note)


def test_a_late_cut_is_still_ours_but_a_later_error_is_not(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid, note = failed_steer(d)
    step(d, ack(nid), CUT, replay(note), CUT)
    assert d.interrupted == {0}


def test_an_interrupt_that_missed_claims_no_later_error(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid, note = failed_steer(d)
    step(d, DONE, ack(nid), replay(note), DONE)       # the interrupt hit nothing
    step(d, CUT)
    assert d.interrupted == set()


def test_an_ignored_interrupt_claims_no_later_error(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    _nid, note = failed_steer(d)
    step(d, replay(note), DONE, CUT)
    assert d.interrupted == set()


def test_a_refused_interrupt_claims_no_error(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    failed_steer(d, answer=["nope"])
    step(d, CUT)
    assert d.interrupted == set()


def test_a_natural_end_claims_no_later_error(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    nid = urgent(d)
    step(d)
    note, = step(d, DONE, ack(nid))                   # it ended before the interrupt
    assert text_of(note).startswith("[Note from")
    step(d, replay(text_of(note)), CUT)               # a real failure of the next turn
    assert d.interrupted == set()


def test_a_cut_turn_without_a_successor_is_an_error_record(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    d.spawned = True
    step(d, replay("p"), DONE)
    calm = notes.queue_note(d.inbox, RUN_ID, "more")
    note, = step(d)
    step(d, replay(text_of(note)))
    nid = urgent(d)
    step(d)
    step(d, ack(nid), CUT)
    d._finalize_raw()
    rec = json.loads(pathlib.Path(d.raw_path).read_text(encoding="utf-8"))
    assert rec["is_error"] is True and rec["subtype"] == "error_during_turn"
    assert rec["note_ids"] == [calm]


@pytest.mark.parametrize("broken", ["render_note", "log_note"])
def test_a_steer_that_cannot_render_or_log_wedges_nothing(tmp_path, monkeypatch, broken):
    d = side_driver(tmp_path, monkeypatch)
    step(d, replay("p"))
    nid = urgent(d)
    step(d)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(notes, broken, boom)
    lines = step(d, ack(nid), CUT)
    if broken == "log_note":
        step(d, replay(text_of(lines[0])), DONE)
        assert d.acked_ids == [nid]
    else:
        assert lines == []
        assert notes.latest_states(d.inbox)[0][nid]["reason"] == "internal_error"
    assert d.steer is None and stream_driver.close_policy(d._state())


def test_an_urgent_note_for_a_dead_claude_stays_in_new(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch, defer=True)
    step(d, replay("p"))
    late = urgent(d)
    d.eof_seen = True
    d._forward_pass()
    assert d.steer is None and d.wqueue.empty()
    d.eof_seen = False
    step(d)                                           # alive again: the steer starts
    d.proc = types.SimpleNamespace(poll=lambda: 1)    # ... and claude dies under it
    step(d, ack(late), CUT)
    d._finalize_notes()
    assert notes.latest_states(d.inbox)[0][late]["state"] == "deferred"
    assert notes.pending_count(d.inbox) == 1


def test_an_urgent_note_past_the_note_cap_interrupts_nothing(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    d.cap = 0
    nid = urgent(d)
    assert step(d) == [] and d.steer is None
    assert notes.latest_states(d.inbox)[0][nid]["reason"] == "cap"


def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(stream_driver.time, "monotonic", lambda: now[0])
    return now


def closes(d):
    return stream_driver.close_policy(d._state())


def record_of(d):
    d.spawned = True
    d._finalize_raw()
    return json.loads(pathlib.Path(d.raw_path).read_text(encoding="utf-8"))


@pytest.mark.parametrize("answered", [True, False])
def test_a_cut_after_the_note_was_read_sends_the_note_again(tmp_path, monkeypatch, answered):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    nid = urgent(d)
    step(d, tool_event("Bash"))
    if answered:
        step(d, ack(nid))
    now[0] += 16
    note, = step(d)
    assert text_of(note).startswith("[Note from")
    assert step(d, replay(text_of(note))) == []
    again, = step(d, CUT)
    assert text_of(again).startswith("[Urgent note") and not closes(d)
    assert step(d, replay(text_of(again))) == []
    step(d, dict(DONE, num_turns=1))
    assert closes(d) and step(d) == []
    rec = record_of(d)
    assert (rec["is_error"], rec["result"]) == (False, "done")
    assert rec["note_ids"] == [nid] and rec["notes_delivered"] == 1
    assert d.forwarded == 1 and msgdir.main_count(d.msg_dir) == 1
    first, second = [r for r in notes.read_log(d.inbox) if r["state"] == "delivered"]
    assert first["interrupted"] is False
    assert first["reason"].startswith("steer_interrupt_failed: no ")
    assert second["interrupted"] is True and second["tool"] == "Bash"
    assert "reason" not in second


def test_a_note_sent_again_for_a_dying_claude_stays_delivered(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    nid, note = failed_steer(d)
    step(d, ack(nid), replay(note))
    assert len(step(d, CUT)) == 1
    d._finalize_notes()                               # claude died before it read the copy
    assert notes.latest_states(d.inbox)[0][nid]["state"] == "delivered"
    assert record_of(d)["subtype"] == "error_during_turn"


def no_turn_opens(d, now):
    """Claude forgot what was sent to it: the steer stops waiting for that turn."""
    assert step(d) == [] and d.steer is not None
    now[0] += stream_driver.STEER_OPEN_WAIT + 0.1
    return step(d)


def dropped_note(d, now):
    """An ordinary note written but unread when a steer cuts the turn, which claude forgets;
    the urgent note is read and answered. Returns (the ordinary id, its text)."""
    step(d, replay("p"))
    calm = notes.queue_note(d.inbox, RUN_ID, "calm")
    line, = step(d)
    nid = urgent(d)
    step(d)
    assert step(d, ack(nid), CUT) == []
    note, = no_turn_opens(d, now)
    assert step(d, replay(text_of(note)), DONE) == []
    assert d.acked_ids == [nid] and list(d.unacked) == [calm]
    return calm, text_of(line)


def test_a_note_claude_dropped_is_sent_once_more_then_given_up(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    calm, text = dropped_note(d, now)
    now[0] += 14
    assert step(d) == [] and not closes(d)
    now[0] += 2
    assert [text_of(m) for m in step(d)] == [text]
    now[0] += 14
    assert step(d) == [] and not closes(d)
    now[0] += 2
    assert step(d) == [] and closes(d)
    line = notes.latest_states(d.inbox)[0][calm]
    assert (line["state"], line["reason"]) == ("undelivered", "not_read_after_interrupt")
    assert os.listdir(os.path.join(d.inbox, notes.UNDELIVERED)) == [calm + ".json"]
    rec = record_of(d)
    assert (rec["is_error"], rec["result"]) == (False, "done")


def test_a_dropped_note_reaches_the_agent_after_the_steer(tmp_path):
    run = Run(tmp_path, poll="0.2", env_extra={"FAKE_INTERRUPT": "drop",
                                               "QWEN_STEER_TIMEOUT": "4"})
    try:
        run.marker("m_tool_waited")
        calm = run.queue("calm")
        run.wait_for(lambda: len(run.received()) == 2)
        nid = run.queue("stop that", urgent=True)
        assert run.wait() == 0, run.stderr
        assert [text_of(m).splitlines()[-1] for m in run.received() if m["type"] == "user"
                ] == ["fix the bug", "calm", "stop that", "calm"]
        rec = run.record()
        assert rec["note_ids"] == [nid, calm] and rec["is_error"] is False
        assert run.trail(calm) == [("queued", None), ("delivered", None)]
    finally:
        run.cleanup()


def test_a_late_echo_acknowledges_the_note_normally(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    calm, text = dropped_note(d, now)
    now[0] += 10
    assert step(d, replay(text), DONE) == []
    assert closes(d) and d.acked_ids[-1] == calm
    now[0] += 100
    assert step(d) == []


def test_two_echoes_of_one_note_leave_the_others_alone(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    calm, text = dropped_note(d, now)
    now[0] += 16
    step(d)                                           # sent again
    step(d, replay(text), DONE)                       # claude had kept the first copy
    assert not closes(d), "the second copy may still start a turn"
    other = notes.queue_note(d.inbox, RUN_ID, "other")
    line, = step(d)
    step(d, replay(text))                             # the second copy: a turn, no ack
    assert list(d.unacked) == [other] and d.turn_in_flight
    step(d, DONE, replay(text_of(line)), DONE)
    assert d.acked_ids[-2:] == [calm, other] and closes(d)
    assert len([r for r in notes.read_log(d.inbox)
                if r["id"] == calm and r["state"] == "delivered"]) == 1


def test_a_second_echo_that_never_comes_holds_the_run_for_one_wait(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    _calm, text = dropped_note(d, now)
    now[0] += 16
    step(d)
    step(d, replay(text), DONE)
    now[0] += 14
    assert not closes(d)
    now[0] += 2
    step(d)
    assert closes(d)


def test_a_working_agent_is_not_idle(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    dropped_note(d, now)
    step(d, tool_event("Bash"))                       # a turn runs, though nothing was echoed
    now[0] += 100
    assert step(d) == [] and not closes(d)
    step(d, DONE)
    now[0] += 14
    assert step(d) == []
    now[0] += 2
    assert len(step(d)) == 1


def test_notes_dropped_with_no_echo_at_all_do_not_wedge_the_run(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    notes.queue_note(d.inbox, RUN_ID, "calm")
    step(d)
    nid = urgent(d)
    step(d)
    assert step(d, ack(nid), CUT) == []
    assert len(no_turn_opens(d, now)) == 1
    now[0] += 16
    assert [text_of(m).splitlines()[-1] for m in step(d)] == ["calm", "stop that"]
    now[0] += 16
    assert step(d) == [] and closes(d)
    assert notes.latest_states(d.inbox)[0][nid]["reason"] == "not_read_after_interrupt"
    assert record_of(d)["subtype"] == "error_during_turn"     # stopped, never went on


def test_an_echo_for_a_note_the_writer_still_holds_waits(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    calm = notes.queue_note(d.inbox, RUN_ID, "calm")
    step(d)
    nid = urgent(d)
    step(d)
    step(d, ack(nid), CUT)
    now[0] += stream_driver.STEER_OPEN_WAIT + 0.1
    d._advance_steer()                                # queued, not booked as written yet
    read_stdout(d, replay(d.pending[nid]["content"]))
    d._process_echoes()
    assert d.acked_ids == [] and list(d.unacked) == [calm]
    step(d)
    step(d)
    assert d.acked_ids == [nid] and list(d.unacked) == [calm]


def test_without_an_interrupt_nothing_is_sent_again(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    first = notes.queue_note(d.inbox, RUN_ID, "one")
    notes.queue_note(d.inbox, RUN_ID, "two")
    _one, two = step(d)
    step(d, replay(text_of(two)), DONE)               # as ever: first in, first out
    assert d.acked_ids == [first]
    now[0] += 1000
    assert step(d) == [] and len(d.unacked) == 1 and not closes(d)


@pytest.mark.parametrize("late", [False, True])
def test_no_second_interrupt_while_one_has_no_answer(tmp_path, monkeypatch, late):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    first = urgent(d, "one")
    step(d)
    now[0] += 16
    step(d)                                           # no response: sent as ordinary
    if late:
        step(d, ack(first))                           # answered after all, no result yet
    second = urgent(d, "two")
    line, = step(d)
    if late:
        assert line == interrupt_of(second)
        step(d, CUT, ack(second), DONE)               # the cut is the first one's
        note, = no_turn_opens(d, now)
        assert text_of(note).startswith("[Note from") and d.interrupted == {0}
        return
    assert text_of(line).startswith("[Note from") and d.steer is None
    step(d, *[replay(e["content"]) for e in d.unacked.values()])
    assert delivered_line(d, second)["reason"] == (
        "steer_interrupt_failed: an earlier interrupt has no answer yet")


def test_one_cut_answers_every_interrupt_claude_took_before_it(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    now = clock(monkeypatch)
    step(d, replay("p"))
    first = urgent(d, "one")
    step(d)
    step(d, ack(first))
    now[0] += 16
    step(d)
    second = urgent(d, "two")
    step(d)
    step(d, ack(second), CUT)
    note, = no_turn_opens(d, now)
    assert text_of(note).startswith("[Urgent note") and d.interrupts == {}


def test_the_reader_keeps_only_the_running_tools_name(tmp_path, monkeypatch):
    d = side_driver(tmp_path, monkeypatch)
    done = {"type": "user", "message": {"content": [{"type": "tool_result"}]}}
    read_stdout(d, tool_event("Read"), tool_event("Bash"), tool_event("Grep", parent="t1"),
                dict(done, parent_tool_use_id="t1"))
    assert d.tool == "Bash"
    read_stdout(d, done)
    assert d.tool is None
    read_stdout(d, tool_event("Bash"), DONE)
    assert d.tool is None
    odd = [{"type": "assistant", "message": m} for m in
           (None, "x", {"content": "x"}, {"content": ["x", {"type": "tool_use"}]})]
    read_stdout(d, tool_event("not a\nname"), *odd,
                {"type": "control_response"}, {"type": "control_response", "response": "x"},
                {"type": "control_response", "response": {"request_id": ["x"]}}, DONE)
    assert d.tool is None and len(d.results) == 2     # the reader lived on


# ---------------------------------------------------------------- no side call outlives us

def test_a_side_call_spawned_after_a_stop_is_killed(tmp_path, monkeypatch):
    # side_ask.run sleeps before it retries, so a spawn can follow the stop
    d = side_driver(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_SIDE_MODE", "hang")
    procs, spawned = [], d._side_spawned
    monkeypatch.setattr(d, "_side_spawned",
                        lambda nid, proc: (procs.append(proc), spawned(nid, proc)))
    d._stop_side()
    d._side_worker("n", side_ask.side_argv([sys.executable, str(FAKE)], "S"), "q")
    assert d.side_done == [("n", None, "stopped")]
    assert procs[0].poll() is not None


def side_pid(run):
    run.wait_for(lambda: run.side_calls())
    return run.side_calls()[0]["pid"]


@POSIX_ONLY
def test_sigterm_kills_a_running_side_call(tmp_path):
    run = side_run(tmp_path, "hang")
    try:
        run.marker("m_tool_waited")
        nid = run.ask()
        pid = side_pid(run)
        run.p.send_signal(signal.SIGTERM)
        assert run.wait(timeout=15) == 143
        run.dead(pid)
        assert run.files(notes.NEW) == [nid + ".json"]      # the next round's driver has it
    finally:
        run.cleanup()


@pytest.mark.skipif(os.name != "nt", reason="a POSIX driver gets a signal it can handle")
def test_terminating_the_driver_ends_a_running_side_call(tmp_path):
    run = side_run(tmp_path, "hang")
    try:
        run.marker("m_tool_waited")
        run.ask()
        pid = side_pid(run)
        run.p.kill()                                  # TerminateProcess: no handler runs
        run.wait_for(lambda: not notes.pid_alive(pid))
    finally:
        run.cleanup()


def test_an_internal_error_leaves_no_side_call(tmp_path):
    run = side_run(tmp_path, "hang", start=False)
    code = ("import sys; sys.path.insert(0, %r)\n"
            "from lib import stream_driver as sd\n"
            "real = sd.Driver._apply_results\n"
            "def boom(self):\n"
            "    import os\n"
            "    if os.path.exists(%r):\n"
            "        raise RuntimeError('boom')\n"
            "    real(self)\n"
            "sd.Driver._apply_results = boom\n"
            "sys.exit(sd.main())\n" % (str(DRIVER.parents[1]), str(run.marker_dir / "m_side")))
    run.argv[1:2] = ["-c", code]
    try:
        run.launch()
        run.marker("m_tool_waited")
        nid = run.ask()
        pid = side_pid(run)
        run.wait()
        assert "internal error (boom)" in run.stderr
        run.wait_for(lambda: not notes.pid_alive(pid))
        assert run.files(notes.NEW) == [nid + ".json"]
    finally:
        run.cleanup()


# ---------------------------------------------------------------- the between-rounds drain

@pytest.mark.parametrize("side, with_msg, taken", [
    ("1", True, ["steer"]), ("0", True, ["how far?", "steer"]),
    ("1", False, ["how far?", "steer"]),
])
def test_the_drain_leaves_an_ask_to_the_side_lane(tmp_path, monkeypatch, side, with_msg, taken):
    d = side_driver(tmp_path, monkeypatch)
    monkeypatch.setenv("QWEN_SIDE_ASK", side)
    ask = notes.queue_note(d.inbox, RUN_ID, "how far?", kind="ask")
    notes.queue_note(d.inbox, RUN_ID, "steer")
    block = supervisor._drain_inbox(d.inbox, "next_round", d.msg_dir if with_msg else None)
    assert [t for t in ("how far?", "steer") if t in block] == taken
    left = [nid for _path, nid in notes.list_new(d.inbox)]
    assert left == ([] if "how far?" in taken else [ask])
    assert not msgdir.ask_seen(d.msg_dir, ask) or (side == "0" and with_msg)
