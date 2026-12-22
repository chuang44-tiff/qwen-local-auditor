"""Phase-1 messaging test double for the stream-json `claude` CLI.

The driver spawns it as
  python tests/fake_claude_stream.py <other flags> --input-format stream-json
  --output-format stream-json --verbose --replay-user-messages
and talks JSON lines over stdin/stdout: the user prompt line comes in, a system/init
goes out, then thinking / text / tool_use / tool_result events and that turn's result --
one JSON object per line, flushed as written. The next user line opens the next turn
(k = 2, 3, 4, ...), with its own system/init.

The isReplay echoes come as real claude sends them (2.1.354, seen on the wire):
  - the message that opens a turn is echoed with the turn's first assistant block, not
    when it is read; an interrupt before that block echoes it, then cuts the turn;
  - notes that waited for a tool call are echoed when it returns, one by one;
  - notes that waited for a turn's result, or for the cut of an interrupt, open ONE turn
    together: one message, one echo, their texts joined with a newline;
  - claude does not wait for the next line after a cut: the notes it holds open their
    turn at once. Here that agent goes back to work: a tool call, parked at g_note_tool.
An interrupt between turns is answered and does nothing.

Knobs (env vars):
  FAKE_STREAM_MODE          ok (default) | crash_before_result | crash_mid_turn2 |
                            ignoreterm | spawn_child | big_line |
                            exit126_after_output | slow_tool | eof_then_wait_stdin |
                            slow_first (turn 1 parks at g_first before its first block)
                            -- unknown: stderr + exit 2
  FAKE_MARKER_DIR           directory; each step drops an atomic marker file named below
  FAKE_GATE_DIR             directory; the fake parks at the gates below until a file
                            with the gate's exact name exists (0.02 s poll, 30 s give-up
                            -> exit 4)
  FAKE_PID_FILE             file; {"pid": own, "child_pid": int|null}, atomic, written
                            as the very first action (spawn_child rewrites it once the
                            child exists, so the driver can target the whole group)
  FAKE_STREAM_TOOL_SECONDS  float, default 1.5 (slow_tool's sleep inside the tool)
  FAKE_INTERRUPT            what an interrupt control_request does: ok (default: success,
                            and a turn parked at a gate ends with an
                            error_during_execution result) | error (refused) | ignore
                            (no response) | natural (success, but the turn ends with its
                            normal result) | exit (as ok, then the fake dies) |
                            drop (as ok, but the cut forgets the notes that waited:
                            real claude was never seen to do that)

Markers: m_prompt_got m_prompt_echoed m_tool1 m_tool_waited m_note_got (a line after
the prompt was read) m_note_echoed m_pre_result1 m_result1 m_crash2_pre
m_stdout_closed m_stdin_eof m_note<k> m_note_tool m_result<k> m_interrupt.
Gates: g_first g_tool g_result1 g_note_tool.

With --fork-session in argv the fake is not a stream session but the driver's side call:
it reads all of stdin, answers with one JSON object and exits (see fork()).
  FAKE_SIDE_FILE            file; one {"argv", "stdin", "pid"} JSON line per call
  FAKE_SIDE_MODE            ok (default) | error | empty | garbage | fail | hang |
                            gate (ok once g_side exists) | gate_fail (exit 1 once
                            it exists) | noconv_once
Marker: m_side.  Gate: g_side.
"""
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time

SESSION_ID = "fake-stream-session-1"
SIDE_MODES = {"ok", "error", "empty", "garbage", "fail", "hang", "gate", "gate_fail",
              "noconv_once"}
INTERRUPTS = {"ok", "error", "ignore", "natural", "exit", "drop"}
MODES = {"ok", "crash_before_result", "crash_mid_turn2", "ignoreterm", "spawn_child",
         "big_line", "exit126_after_output", "slow_tool", "eof_then_wait_stdin",
         "slow_first"}
USAGE = ("usage: python tests/fake_claude_stream.py [other flags] --input-format "
         "stream-json --output-format stream-json --verbose --replay-user-messages")
# The spawn_child decoy: a real second process that shrugs off SIGTERM, so only a
# group-wide kill stops it.
CHILD_CODE = ("import signal,time\n"
              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
              "time.sleep(600)")
NOTES = queue.Queue()
OUT_LOCK = threading.Lock()
INTERRUPTED = threading.Event()  # an interrupt that ends the running turn came in
STATE = {"child_pid": None, "running": False}


def emit(obj):
    """One event = one JSON line, flushed; a lock keeps the reader thread's echoes whole."""
    with OUT_LOCK:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def _exit(code):
    """End NOW: flush and os._exit. sys.exit() would run interpreter shutdown, and the
    daemon stdin reader still blocked on read() then races the teardown: when the
    driver closes stdin a beat later, the doomed thread wakes, cannot re-enter the
    half-torn-down interpreter and abort()s -- turning our exit 1 into signal 6."""
    try:
        sys.stdout.flush()
    except OSError:  # a driver that closed the pipe must not mask our exit code
        pass
    try:
        sys.stderr.flush()
    except OSError:
        pass
    os._exit(code)


def _write_atomic(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def marker(name):
    path = os.environ.get("FAKE_MARKER_DIR")
    if path:
        _write_atomic(os.path.join(path, name), name)


def write_pid_file():
    path = os.environ.get("FAKE_PID_FILE")
    if path:
        _write_atomic(path, json.dumps({"pid": os.getpid(),
                                        "child_pid": STATE["child_pid"]}))


def read_stdin():
    # The one stdin reader: user notes land on NOTES as content strings; anything else
    # (unparseable, other shapes) is ignored; EOF puts the None sentinel.
    lines = 0
    for raw in sys.stdin.buffer:
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "control_request":
            record_line(obj)
            interrupt(obj)
        if (isinstance(obj, dict) and obj.get("type") == "user"
                and isinstance(obj.get("message"), dict)
                and obj["message"].get("role") == "user"
                and isinstance(obj["message"].get("content"), str)):
            record_line(obj)
            NOTES.put(obj["message"]["content"])
            lines += 1
            if lines > 1:
                marker("m_note_got")
    NOTES.put(None)


def interrupt(request):
    """Answer one control_request as FAKE_INTERRUPT says; wait_gate sees the event."""
    how = os.environ.get("FAKE_INTERRUPT", "ok")
    response = {"subtype": "success", "request_id": request.get("request_id")}
    if how == "error":
        response.update(subtype="error", error="nope")
    if how != "ignore":
        emit({"type": "control_response", "response": response})
    if how in ("ok", "natural", "exit", "drop") and STATE["running"]:
        INTERRUPTED.set()
    marker("m_interrupt")


def record_line(obj):
    """FAKE_LINES_FILE: the test's witness to exactly what the driver forwarded -- the
    whole parsed object of each user or control_request line, one JSON line per line received."""
    path = os.environ.get("FAKE_LINES_FILE")
    if not path:
        return
    with OUT_LOCK:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
            fh.flush()


def drain_notes():
    """A tool boundary: echo every queued note by itself (isReplay) + m_note_echoed.

    The EOF sentinel is put back so the turn loop still sees it.
    """
    while True:
        try:
            note = NOTES.get_nowait()
        except queue.Empty:
            return
        if note is None:
            NOTES.put(None)
            return
        emit(echo(note))
        marker("m_note_echoed")


def next_message():
    """What opens the next turn: everything that waits, as one message; None at EOF."""
    batch = [NOTES.get()]
    while batch[-1] is not None:
        try:
            batch.append(NOTES.get_nowait())
        except queue.Empty:
            return "\n".join(batch)
    if len(batch) == 1:
        return None
    NOTES.put(None)                              # the EOF sentinel ends the next turn
    return "\n".join(batch[:-1])


def start_turn():
    INTERRUPTED.clear()
    STATE["running"] = True
    emit(init_event())


def end_turn(event):
    STATE["running"] = False                     # first: a later interrupt cuts nothing
    emit(event)


def wait_gate(name):
    """Park until FAKE_GATE_DIR/name exists; 30 s -> exit 4. Notes keep waiting. True
    when an interrupt cut the turn here."""
    gate_dir = os.environ.get("FAKE_GATE_DIR")
    if not gate_dir:
        return False
    path = os.path.join(gate_dir, name)
    deadline = time.time() + 30.0
    while not os.path.exists(path):
        if INTERRUPTED.is_set():
            return os.environ.get("FAKE_INTERRUPT", "ok") != "natural"
        if time.time() > deadline:
            _exit(4)
        time.sleep(0.02)
    return False


def block_forever():
    # ignoreterm: the driver must escalate past the ignored SIGTERM to a group kill.
    while True:
        time.sleep(0.1)


def init_event():
    return {"type": "system", "subtype": "init", "session_id": SESSION_ID}


def echo(content):
    return {"type": "user", "message": {"role": "user", "content": content},
            "isReplay": True, "session_id": SESSION_ID}


def thinking(n):
    return {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "ZZTHINKZZ turn %d" % n}]}}


def text(n):
    return {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "ZZASSISTZZ turn %d reply" % n}]}}


def tool_use(n):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu-%d" % n, "name": "Bash",
         "input": {"command": "true"}}]}}


def tool_result(n):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu-%d" % n, "content": "done"}]}}  # no isReplay


def result(k):
    # total_cost_usd is cumulative (0.01, 0.02, ...); usage/duration are per turn.
    return {"type": "result", "subtype": "success", "is_error": False,
            "num_turns": 1, "duration_ms": 40 + k, "result": "answer turn %d" % k,
            "session_id": SESSION_ID,
            "usage": {"input_tokens": 100 * k, "output_tokens": 10 * k,
                      "cache_read_input_tokens": 5,
                      "cache_creation": {"ephemeral_5m_input_tokens": 7},
                      "server_tool_use": {"web_search_requests": 0}},
            "total_cost_usd": round(0.01 * k, 2),
            "permission_denials": [{"tool_name": "Bash", "tool_use_id": "tu-1"},
                                   {"tool_name": "Read", "turn": k}]}


def cut_result():
    return {"type": "result", "subtype": "error_during_execution", "is_error": True,
            "num_turns": 1, "session_id": SESSION_ID,
            "usage": {"input_tokens": 7, "output_tokens": 3}}


def check_flags(argv):
    if "--help" in argv:
        print(USAGE)
        _exit(0)
    if len(argv) >= 2 and argv[-2] == "--":
        argv = argv[:-2]  # a trailing "-- <prompt>" pair is none of our business
    missing = []
    for flag, value in (("--input-format", "stream-json"),
                        ("--output-format", "stream-json")):
        if not any(argv[i] == flag and i + 1 < len(argv) and argv[i + 1] == value
                   for i in range(len(argv))):
            missing.append("%s %s" % (flag, value))
    for flag in ("--verbose", "--replay-user-messages"):
        if flag not in argv:
            missing.append(flag)
    if missing:
        sys.stderr.write("fake_claude_stream: missing required flag(s): %s\n"
                         % ", ".join(missing))
        _exit(2)


def record_side_call(call):
    """Append one line to FAKE_SIDE_FILE and return how many it now holds. Two side calls
    can run at once and Windows has no atomic append, hence the lock file."""
    path = os.environ.get("FAKE_SIDE_FILE")
    if not path:
        return 1
    lock = path + ".lock"
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):  # Windows: one being deleted is denied
            time.sleep(0.01)
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(call) + "\n")
        with open(path, encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    finally:
        os.remove(lock)


def fork(argv):
    """The side call: the question on stdin, one `--output-format json` object out."""
    question = sys.stdin.buffer.read().decode("utf-8", "replace")
    calls = record_side_call({"argv": argv, "stdin": question, "pid": os.getpid()})
    marker("m_side")
    mode = os.environ.get("FAKE_SIDE_MODE", "ok")
    if mode not in SIDE_MODES:
        sys.stderr.write("fake_claude_stream: unknown FAKE_SIDE_MODE %r\n" % mode)
        _exit(2)
    if mode == "fail":
        _exit(1)
    if mode == "noconv_once" and calls == 1:
        sys.stderr.write("No conversation found with session ID: X\n")
        _exit(1)
    if mode == "hang":
        time.sleep(60)
    if mode in ("gate", "gate_fail"):
        wait_gate("g_side")
    if mode == "gate_fail":
        _exit(1)
    if mode == "garbage":
        print("not json")
    else:
        emit({"type": "result", "is_error": mode == "error",
              "result": "" if mode == "empty" else "side answer",
              "usage": {"input_tokens": 50, "output_tokens": 5}})
    _exit(0)


def main():
    if "--fork-session" in sys.argv:
        fork(sys.argv[1:])  # before the pid file: that one belongs to the stream session
    write_pid_file()  # the very first action, before stdin or a single event
    argv = sys.argv[1:]
    check_flags(argv)
    mode = os.environ.get("FAKE_STREAM_MODE", "ok")
    if mode not in MODES:
        sys.stderr.write("fake_claude_stream: unknown FAKE_STREAM_MODE %r\n" % mode)
        _exit(2)
    if os.environ.get("FAKE_INTERRUPT", "ok") not in INTERRUPTS:
        sys.stderr.write("fake_claude_stream: unknown FAKE_INTERRUPT\n")
        _exit(2)
    tool_seconds = float(os.environ.get("FAKE_STREAM_TOOL_SECONDS", "1.5"))
    threading.Thread(target=read_stdin, daemon=True).start()

    if mode == "ignoreterm":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "spawn_child":
        child = subprocess.Popen([sys.executable, "-c", CHILD_CODE])
        STATE["child_pid"] = child.pid
        write_pid_file()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    prompt = NOTES.get()
    if prompt is None:
        _exit(0)  # EOF before the prompt: nothing was asked, nothing to say
    marker("m_prompt_got")
    start_turn()
    cut = mode == "slow_first" and wait_gate("g_first")
    emit(echo(prompt))
    marker("m_prompt_echoed")

    if mode == "exit126_after_output":
        _exit(126)  # init + echo are already on the wire
    if mode == "crash_before_result":
        emit(thinking(1))
        emit(text(1))
        _exit(1)  # no result, ever

    if mode == "eof_then_wait_stdin":
        # The Windows hang reproduced on POSIX: stdout says the turn is over, the
        # process says it exits only once its stdin closes -- the two wait on each
        # other unless the driver treats stdout EOF as the end of the run.
        emit(thinking(1))
        emit(text(1))
        sys.stdout.flush()
        os.close(1)                     # the driver's reader sees a real stdout EOF...
        try:
            sys.stdout.close()          # ...and no half-flushed wrapper ever writes fd 1
        except OSError:
            pass
        marker("m_stdout_closed")
        while NOTES.get() is not None:  # the daemon reader's EOF sentinel ends the wait:
            pass                        # the driver closed our stdin (items before it: notes)
        marker("m_stdin_eof")           # the test's witness that stdin really closed
        os._exit(1)                     # and only now does the "claude" finish exiting

    if mode == "big_line":
        emit({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Z" * 5242880}]}})  # one ~5 MiB line
    if not cut:
        cut = first_reply(mode, tool_seconds)
    if cut and os.environ.get("FAKE_INTERRUPT") == "drop":
        while not NOTES.empty():
            NOTES.get_nowait()
    back_to_work = cut and not NOTES.empty()     # before the cut shows: what comes after
    end_turn(cut_result() if cut else result(1))  # it is no note that waited
    if cut and os.environ.get("FAKE_INTERRUPT") == "exit":
        _exit(1)
    marker("m_result1")

    k = 2
    while True:
        note = next_message()
        if note is None:
            if mode == "ignoreterm":
                block_forever()
            _exit(0)  # a closed stdin ends a well-behaved session
        start_turn()  # one init per turn
        if mode == "crash_mid_turn2" and k == 2:
            marker("m_crash2_pre")
            _exit(1)  # the note is never echoed: the turn dies mid-air
        emit(echo(note))
        marker("m_note%d" % k)
        emit(thinking(k))
        emit(text(k))
        emit(tool_use(k))
        cut = False
        if back_to_work and "[Urgent note" not in note:
            marker("m_note_tool")
            cut = wait_gate("g_note_tool")
        if not cut:
            emit(tool_result(k))
        back_to_work = cut and not NOTES.empty()
        end_turn(cut_result() if cut else result(k))
        marker("m_result%d" % k)
        k += 1


def first_reply(mode, tool_seconds):
    """Turn 1 after its echo; True when an interrupt cut it."""
    emit(thinking(1))
    emit(text(1))

    if mode == "ignoreterm":
        block_forever()  # never a result, never an exit: force-kill is the only way out

    emit(tool_use(1))
    marker("m_tool1")
    if mode == "slow_tool":
        time.sleep(tool_seconds)
    elif os.environ.get("FAKE_GATE_DIR"):
        marker("m_tool_waited")
        if wait_gate("g_tool"):
            return True
    emit(tool_result(1))
    drain_notes()
    marker("m_pre_result1")
    return wait_gate("g_result1")


if __name__ == "__main__":
    main()
