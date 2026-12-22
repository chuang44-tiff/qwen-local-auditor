"""The driver between qwen-agent.sh and claude: streamed input, notes in, one record out.

`qwen-agent.sh` builds this instead of running claude directly (spec 4.3):

  ... "$QA_PY" lib/stream_driver.py --inbox DIR --prompt-file F --raw RAW
      [--defer-on-end] [--bash BASH] [--msg-dir DIR]
      -- <claude argv without the trailing -- PROMPT>

The driver adds `--input-format stream-json --output-format stream-json --verbose
--replay-user-messages`, writes the prompt (the prompt file's whole text) as the first
user line, and forwards the agent's inbox notes (`lib/notes.py`) as further user lines
with the `[Note from <from> at HH:MM:SS local time]` header (K10: the time the note was
QUEUED). A forwarded note counts as delivered when its `isReplay` echo comes back; the
first echo is the initial prompt's and is skipped (K6). Claude joins the notes that waited
for the end of a turn into ONE message with one echo, their texts separated by a newline
(notes that waited for a tool call are echoed one by one): an echo acknowledges every note
whose whole text it holds. One that holds none we know acknowledges the oldest, and so does
one that holds a single note in a run without an interrupt (FIFO). Tool results (`type ==
"user"` without `isReplay`) are ignored.

`--msg-dir` (spec 12.2) makes the driver the delivery witness the
qla_msg server reads: an `ask` note gets its `seen/ask-<id>` marker BEFORE its
stdin line is queued (a marker that cannot be written sweeps the note
`undelivered: marker_failed` and forwards nothing), and every delivered `note`
or `ask` bumps `seen/main-count` at the echo. `share` and `harness` notes do
neither. A driver without `--msg-dir` marks and counts nothing.

Asks on the side: with `--msg-dir` and QWEN_SIDE_ASK not 0, an `ask` is not forwarded.
A tool-less fork of the session (`lib/side_ask.py`) answers it and the driver publishes
that reply `via: side`; the agent never sees the ask, so it gets no marker, bumps no
count and never uses up QWEN_NOTE_MAX_PER_RUN. At most QWEN_SIDE_ASK_MAX (default 2) run
at once, each for at most QWEN_SIDE_ASK_TIMEOUT seconds (default 120); an ask also waits
that long for a session id to fork. One worker thread per call only runs the fork and
hands back the outcome: the main thread alone touches the inbox. The ask's file stays in
`new/` until it is settled, which holds stdin open (P1). While the agent is working a
failed call is forwarded as an ordinary note; its `delivered` line then reads
`side_ask_failed: <why>`.
After claude has exited the driver still answers what waits, from the ended session; an
ask that fails then stays in `new/`. However the driver ends, it stops its side calls.
Once the agent has nothing left to do (no turn in flight, or claude gone) asks hold the
run open for one QWEN_SIDE_ASK_TIMEOUT in total, however many there are and any
QWEN_NOTE_GRACE included; only a new turn resets that clock. When it runs out the side
calls are killed, what is unanswered stays in `new/` and the run closes as usual. A side
call that fails while the agent is idle leaves its ask in `new/` too: forwarding it would
start another turn, whose reply would replace the finished answer in the record.

Steer now: a note with `urgent: true` goes before every waiting note and stops the
running turn first. The driver writes Claude Code's interrupt `control_request` (id
`steer-<note id>`), waits for its `control_response` and for the turn's `result`, each
for at most QWEN_STEER_TIMEOUT seconds (default 15), and only then forwards the note. A
turn can be stopped from its `system/init` on: claude echoes what opened it with the first
assistant block, or before the cut, and keeps it in the session. The moment a turn ends
claude opens the next one from the notes it has not read yet, and the urgent note would
wait behind that whole turn. So with unread notes the driver waits for that `init` (at most
5 s), interrupts again (`steer-<note id>-2`, 3 interrupts at most) and forwards the urgent
note after the second cut; the other notes were read, in their order, and stay in the
session. The urgent note is not written earlier, to be merged with them: its header says
whether something was stopped, which only the cut can tell. One steer at a time;
until it is over no other note is forwarded, the agent counts as busy, and a failed side ask waits with its fallback. A turn that ended by itself in the meantime
keeps its answer and the note is an ordinary one; so is the note of an interrupt that was
refused or not answered (`steer_interrupt_failed: <why>`). With no turn in flight there is
nothing to stop. If claude goes first the note stays in `new/`, as if never picked up. The
`delivered` line and the activity line say `urgent`, `interrupted` and `tool`, the name of
the tool that was running; the activity line of a real stop also has `stopped_t`, when it
happened, since no hook fires for the call that was cut. A turn that our own interrupt cut
(`error_during_execution`) is never the record and never its error, unless no turn followed
it. At most one interrupt is unanswered at a time: an urgent note that finds one goes out
as an ordinary note.

After an interrupt claude may have lost what it was sent, so from the first one on (and
only then): a cut that comes after its note was read, with nothing else to go on with,
sends that note once more, now with the urgent header; it is still one note.
A note still without its echo when claude has been idle for QWEN_STEER_TIMEOUT is sent
once more, and after a second such wait it is `undelivered: not_read_after_interrupt` and
holds nothing open. Idle means that a result was the last thing to happen: no `init`, echo
or assistant event since. If both copies are echoed, the second acknowledges nothing.

Threads, not select (Windows-safe): a reader drains claude's stdout continuously and
keeps ONLY the allowlist -- `result` events, `system/init` (the session id), the
replayed `user` events, the `control_response` to an interrupt of ours and the NAME of the
top-level tool that is running; every thinking event, assistant text, tool input and tool
output is discarded and never written anywhere. A writer drains a queue into claude's
stdin; a BrokenPipeError marks unacknowledged notes `undelivered: crashed`. The main
thread runs the state machine plus the inbox poll on one Condition.

Close rule (P1): `turn_in_flight` starts True; writing a note or reading its echo sets
it True; a `result` clears it ONLY when the writer queue (`pending`) and the waiting-for
echo set (`unacked`) are both empty; stdin closes when it is False, `new/`, `pending`
and `unacked` are all empty, no steer is under way and no second copy is awaited -- the whole test lives in
`close_policy(state) -> bool` so phases 1.5/2 can keep an agent waiting for a reply.
Per-run cap QWEN_NOTE_MAX_PER_RUN (default 20): notes beyond it move to `undelivered/`
with reason `cap`. QWEN_NOTE_GRACE (default 0) makes the DRAIN wait that many seconds
first; QWEN_NOTE_POLL (default 1 s) is the test-visible poll interval.

The final `$RAW` record (one JSON line, `type: "result"`) is written ONLY when at least
one `result` arrived: the LAST result's fields, with `num_turns`, `duration_ms` and the
numeric `usage` keys summed per turn, `total_cost_usd` the last (cumulative), denials
concatenated and de-duplicated only among entries whose `tool_use_id` is a non-empty
string, the FIRST errored turn's error fields, and the additive `stream: true`,
`notes_delivered` and `note_ids`. When asks were answered on the side it also has
`side_asks` (how many), and `usage` includes the side calls' tokens. While only side asks
hold the run open the record is already there, with `side_hold: true`; the end replaces it
(a signal or a lost side ask during the hold leaves the mark), so a --timeout then costs no
finished answer.
Crash rules: no `result` ever -> `$RAW` is left EMPTY (a spawn failure leaves it untouched);
turn in flight after an earlier result -> the record carries `is_error: true` and
`subtype: "error_during_turn"`, and so does one whose last turn was cut by our interrupt.
Exit codes (P4/P7):
127/126 for a failed spawn or a claude that exited 126/127 having written ZERO stdout
bytes (so run_claude's retry path works); 1 for 126/127 after some output or 0/124/137
before any result; every other code propagates (negative -> 128 + (-rc)). On
SIGTERM/SIGINT (and in the abnormal finally) claude's whole process group gets
SIGTERM, then SIGKILL after at most 2 s (POSIX killpg under start_new_session; a
Windows Job Object with KILL_ON_JOB_CLOSE), the reader joins with a 1 s cap, and the
driver exits 128 + signum.

`--defer-on-end` (until-done rounds, P2): notes still in `new/` at exit are logged
`deferred` and LEFT there (an ask is only left: the next driver answers it on the side,
it needs no agent); without the flag the driver leaves `new/` alone. `--dry-run`
prints the `# stream:` line above the argv and starts nothing.
"""
import argparse
import collections
import contextlib
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import msgdir, notes, side_ask, watch  # noqa: E402

STREAM_FLAGS = ["--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--replay-user-messages"]
DEFAULT_NOTE_MAX_PER_RUN = 20
DEFAULT_POLL = 1.0
EXIT_NOFILE, EXIT_NOEXEC = 127, 126
KILL_WAIT = 2.0                    # s from the group SIGTERM to the group SIGKILL
READER_JOIN = 1.0                  # s the reader gets to finish draining
DEFAULT_SIDE_TIMEOUT = 120.0
DEFAULT_SIDE_MAX = 2
DEFAULT_STEER_TIMEOUT = 15.0
STEER_OPEN_WAIT = 5.0              # s a steer gives claude to open a turn from unread notes
STEER_TRIES = 3                    # interrupts one urgent note may send
CUT_SUBTYPE = "error_during_execution"    # the result of a turn an interrupt stopped
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")   # a model may invent any other "name"
NOTE_READ_TRIES = 5                # passes that may fail to read a note file before the sweep


def close_policy(state):
    """True when stdin may close (P1): the latest written message got its `result`,
    nothing is queued for the writer, nothing waits for its echo, and `new/` is empty.
    Phases 1.5/2 extend this to keep an agent alive between turns."""
    return (not state["turn_in_flight"] and not state["pending"]
            and not state["unacked"] and not state["new"])


def _numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _blocks(event):
    """The content blocks of a stream event's message, whatever shape it came in."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def merge_results(results, notes_delivered, note_ids, side_asks=0, side_usage=None,
                  interrupted=frozenset()):
    """The final record, built from the per-turn results exactly as 4.3 specifies:
    the LAST result's fields, then summed per-turn figures, the cumulative cost as-is,
    de-duplicated denials, the first errored turn's error fields, and the trio. The
    side calls' numeric `side_usage` is added to `usage`; `side_asks` only when not 0.
    `interrupted` holds the indexes of the turns our own interrupts cut: they count in
    the sums, but are neither the last result nor an error while there is any other."""
    whole = [rec for i, rec in enumerate(results) if i not in interrupted] or results[-1:]
    last = whole[-1]
    merged = dict(last)
    for key in ("num_turns", "duration_ms"):
        total = None
        for rec in results:
            if _numeric(rec.get(key)):
                total = (total or 0) + rec[key]
        if total is not None:
            merged[key] = total
    summed, last_usage = {}, last.get("usage") if isinstance(last.get("usage"), dict) else {}
    for rec in results:
        usage = rec.get("usage")
        if isinstance(usage, dict):
            for name, value in usage.items():
                if _numeric(value):
                    summed[name] = summed.get(name, 0) + value
    final_usage = {}
    for name, value in last_usage.items():
        final_usage[name] = summed[name] if name in summed else value   # nested dicts:
    for name, value in summed.items():                                   # last's, as-is
        final_usage.setdefault(name, value)
    if isinstance(last.get("usage"), dict):
        merged["usage"] = final_usage
    if side_usage:
        usage = merged["usage"] = dict(final_usage)
        for name, value in side_usage.items():
            if _numeric(usage.get(name, 0)):
                usage[name] = usage.get(name, 0) + value
    denials, seen_ids = [], set()
    for rec in results:
        for entry in rec.get("permission_denials") or []:
            if isinstance(entry, dict):
                tool_use_id = entry.get("tool_use_id")
                if isinstance(tool_use_id, str) and tool_use_id:
                    if tool_use_id in seen_ids:
                        continue
                    seen_ids.add(tool_use_id)
            denials.append(entry)
    merged["permission_denials"] = denials
    if interrupted and _numeric(results[-1].get("total_cost_usd")):
        merged["total_cost_usd"] = results[-1]["total_cost_usd"]
    errored = next((rec for rec in whole if rec.get("is_error")), None)
    if errored is not None:
        merged["is_error"] = True
        for key in ("subtype", "api_error_status", "terminal_reason"):
            if key in errored:
                merged[key] = errored[key]
    merged["stream"] = True
    merged["notes_delivered"] = notes_delivered
    merged["note_ids"] = list(note_ids)
    if side_asks:
        merged["side_asks"] = side_asks
    return merged


def _resolve_claude(argv, bash):
    """K8/P9: on POSIX exec CLAUDE_ARGV[0] as given (an unexecutable file stays exit
    126 -- spawn_permission_error covers it). Only on Windows: a path-qualified name
    is checked with os.path.isfile, otherwise shutil.which then a scan of PATH for an
    extensionless file, and a `#!` script runs through $BASH."""
    exe = argv[0]
    if os.name != "nt":
        return list(argv)
    found = None
    if os.path.isabs(exe) or os.sep in exe or (os.altsep and os.altsep in exe):
        if os.path.isfile(exe):
            found = exe
    else:
        found = shutil.which(exe)
        if not found:
            for folder in os.environ.get("PATH", "").split(os.pathsep):
                candidate = os.path.join(folder, exe)
                if os.path.isfile(candidate):
                    found = candidate
                    break
    if not found:
        raise FileNotFoundError("claude not found: %s" % exe)
    try:
        with open(found, "rb") as fh:
            shebang = fh.read(2) == b"#!"
    except OSError:
        shebang = False
    if shebang:
        import pathlib
        return [(bash or "bash"), pathlib.PurePath(found).as_posix()] + list(argv[1:])
    return [found] + list(argv[1:])


if os.name == "nt":                                          # ctypes only on Windows
    import ctypes

    class _BasicLimit(ctypes.Structure):                     # ntobjapi.h, packed=False
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64)]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    class _Job:
        """A Job Object that kills its members when its handle closes: the driver's
        death -- or its _kill_group -- takes claude's whole subtree with it."""

        def __init__(self):
            self.handle = None
            try:
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.CreateJobObjectW(None, None)
                if not handle:
                    return
                info = _ExtendedLimit()
                info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
                if not kernel32.SetInformationJobObject(
                        handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                        ctypes.byref(info), ctypes.sizeof(info)):
                    kernel32.CloseHandle(handle)
                    return
                self.handle = handle
            except Exception:
                self.handle = None

        def assign(self, proc):
            # Known gap: Popen has no `handle` (it is `_handle`), so this does nothing
            # and claude is in no job. Joining it would also end, at every driver exit,
            # whatever the agent left running on purpose.
            with contextlib.suppress(Exception):
                self.add(proc.handle)

        def add(self, handle):
            if not self.handle:
                return
            with contextlib.suppress(Exception):
                ctypes.windll.kernel32.AssignProcessToJobObject(
                    self.handle, ctypes.c_void_p(int(handle)))

        def kill(self):
            if self.handle:
                with contextlib.suppress(Exception):
                    ctypes.windll.kernel32.CloseHandle(self.handle)
                self.handle = None


class Driver:
    # Defaults for an instance built without __init__ (an in-process test stubs
    # one up): a driver with no msg dir marks nothing, counts nothing and has no
    # side lane, and no steer is under way.
    msg_dir = None
    side_on = False
    steer = None
    _main_warned = False

    def __init__(self, inbox, prompt, raw_path, defer_on_end=False, bash=None,
                 msg_dir=None):
        self.inbox = str(inbox)
        self.prompt = prompt
        self.raw_path = str(raw_path)
        self.defer_on_end = bool(defer_on_end)
        self.bash = bash
        self.msg_dir = str(msg_dir) if msg_dir else None
        self.cap = self._env_int("QWEN_NOTE_MAX_PER_RUN", DEFAULT_NOTE_MAX_PER_RUN)
        self.poll_interval = self._env_float("QWEN_NOTE_POLL", DEFAULT_POLL)
        self.grace = self._env_float("QWEN_NOTE_GRACE", 0.0)
        self.activity = os.environ.get("QWEN_WATCH_ACTIVITY")
        self.cond = threading.Condition()
        self.pending = {}                    # note id -> entry handed to the writer
        self.unacked = {}                    # note id -> entry written, echo awaited
        self.eof_seen = False                # the reader drained stdout to EOF
        self.wqueue = queue.Queue()
        self.results = []                    # appended by the reader, applied by the main
        self._results_applied = 0            # thread (P1: a result clears the flag only
                                             # when pending AND unacked are empty)
        self.echoes = []                     # (content or None, how many results came before)
        self.unreadable = {}                 # note id -> passes that could not read its file
        self.session_id = None
        self.stdout_bytes = 0
        self.turn_in_flight = True           # P1: the prompt is in flight from the start
        self.forwarded = 0
        self.seen_ids = set()
        self.acked_ids = []
        self.signum = None
        self.spawned = False
        self.proc = None
        self.job = None
        self.reader = None
        self.writer = None
        self.claude_argv = []                # resolved by _spawn
        self.side_on = notes.side_ask_on() and bool(self.msg_dir)
        self.side_timeout = self._side_setting("QWEN_SIDE_ASK_TIMEOUT", DEFAULT_SIDE_TIMEOUT)
        self.side_max = self._side_setting("QWEN_SIDE_ASK_MAX", DEFAULT_SIDE_MAX, least=1)
        self.side_queue = collections.deque()   # asks waiting for a session or a free slot
        self.side_running = {}               # note id -> entry whose worker thread runs
        self.side_answered = set()
        self.side_given_up = set()           # failed with the agent idle: left in new/
        self.side_idle_since = None          # when the agent last had nothing left to do
        self.side_usage = {}
        self.raw_held = 0                    # results in the $RAW written before the hold
        self.side_lost = False               # a side call died, not by our hand
        self.side_job = None
        self.side_held = []                  # (entry, reason): failed during a steer
        self.steer_timeout = self._side_setting("QWEN_STEER_TIMEOUT", DEFAULT_STEER_TIMEOUT)
        self.steer = None                    # the urgent note whose turn is being stopped
        self.interrupted = set()             # indexes into results: turns we cut
        # shared with the reader, under self.cond:
        self.interrupts = {}                 # request id -> an interrupt that may still cut
                                             # a turn: {"note_id", "body", "tool", "cut",
                                             # "answer": None or (why refused or None,
                                             # how many results came before it)}
        self.tool = None                     # name of the top-level tool that is running
        self.working = False                 # a turn is open: its init, its echo or an
                                             # assistant event came after the last result
        # only used once an interrupt was sent:
        self.steered = False
        self.idle_since = None               # when a result was applied, None after an echo
        self.to_repeat = []                  # interrupts that cut the turn that read their note
        self.spare_echoes = []               # [text, holds stdin open]: a note's other copy
        self.closing = False
        # shared with the worker threads, so only touched under self.cond:
        self.side_done = []                  # (note id, answer or None, failure reason)
        self.side_procs = {}                 # note id -> its running Popen
        self.side_stopped = False
        self._first_echo_done = False
        self._graced = False
        self._task_warned = False
        self._wake = 0                       # generation: bumped under the lock at every
                                             # state change -- a Condition.notify that
                                             # lands between a check and wait_for() is
                                             # otherwise lost, and the driver would
                                             # sleep out the whole poll interval with
                                             # work outstanding (P1: writer moved the
                                             # note after close_policy read `pending`)

    @staticmethod
    def _env_int(name, default):
        try:
            return max(0, int(os.environ.get(name, "")))
        except ValueError:
            return default

    @staticmethod
    def _env_float(name, default):
        try:
            value = float(os.environ.get(name, ""))
        except ValueError:
            return default
        return value if value >= 0 else default

    @staticmethod
    def _side_setting(name, default, least=0):
        """A positive number from the environment or the config file, at least `least`;
        a malformed or (with no `least`) non-positive one is the default."""
        try:
            value = max(type(default)(watch._setting(name, default)), least)
            return value if value > 0 and math.isfinite(value) else default
        except (ValueError, OverflowError):
            return default

    # ---------------------------------------------------------------- spawn
    def _spawn(self, claude_argv):
        self.claude_argv = _resolve_claude(claude_argv, self.bash)
        argv = self.claude_argv + STREAM_FLAGS
        kwargs = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": None,
                  "close_fds": True}
        if os.name == "posix":
            kwargs["start_new_session"] = True     # our own group: killpg takes the subtree
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.proc = subprocess.Popen(argv, **kwargs)
        if os.name == "nt":
            self.job = _Job()
            self.job.assign(self.proc)
        self.spawned = True

    # ---------------------------------------------------------------- threads
    def _wake_locked(self):
        """Call while holding self.cond: the state changed -- make sure any thread
        waiting (or about to) on the condition wakes for it, no matter the timing."""
        self._wake += 1
        self.cond.notify_all()

    def _reader_loop(self):
        try:
            for raw in self.proc.stdout:           # binary lines, no length cap
                self.stdout_bytes += len(raw)
                try:
                    event = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "result":
                    with self.cond:
                        self.tool = None
                        self.working = False
                        self.results.append(event)
                        self._wake_locked()
                elif kind == "system" and event.get("subtype") == "init":
                    session = event.get("session_id")
                    with self.cond:
                        if isinstance(session, str):
                            self.session_id = session
                        self.working = True        # claude sends one as each turn opens
                        self._wake_locked()
                elif kind == "user" and event.get("isReplay") is True:
                    message = event.get("message")
                    content = message.get("content") if isinstance(message, dict) else None
                    with self.cond:
                        self.working = True
                        self.echoes.append((content if isinstance(content, str) else None,
                                            len(self.results)))
                        self._wake_locked()
                elif kind == "control_response":
                    self._read_response(event.get("response"))
                elif kind in ("assistant", "user"):
                    if event.get("parent_tool_use_id") is None:
                        if kind == "assistant":
                            with self.cond:
                                self.working = True
                        self._read_tool(event)
                elif isinstance(kind, str) and kind.startswith("task_"):
                    if not self._task_warned:          # O3: one line, then carry on
                        self._task_warned = True
                        self._warn("unexpected %s event (O3): ignored" % kind)
        except (OSError, ValueError):
            pass
        finally:
            with self.cond:
                self.eof_seen = True
                self._wake_locked()

    def _read_response(self, response):
        """Reader thread: the answer to one of our interrupts; any other is ignored."""
        request_id = response.get("request_id") if isinstance(response, dict) else None
        if not isinstance(request_id, str):
            return
        why = None
        if response.get("subtype") != "success":
            error = response.get("error")
            why = " ".join(error.split())[:200] if isinstance(error, str) else ""
            why = why or "refused"
        with self.cond:
            interrupt = self.interrupts.get(request_id)
            if interrupt is not None and interrupt["answer"] is None:
                interrupt["answer"] = (why, len(self.results))
                self._wake_locked()

    def _read_tool(self, event):
        """Reader thread: keep the name of the tool that runs, and nothing else of it."""
        for block in _blocks(event):
            if block.get("type") == "tool_use":
                name = block.get("name")
                known = isinstance(name, str) and TOOL_NAME_RE.fullmatch(name)
                with self.cond:
                    self.tool = name if known else None
            elif block.get("type") == "tool_result":
                with self.cond:
                    self.tool = None

    def _writer_loop(self):
        while True:
            item = self.wqueue.get()
            if item is None:
                return
            note_id, line = item              # note_id None: the prompt or an interrupt
            try:
                self.proc.stdin.write(line.encode("utf-8", "replace") + b"\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._fail_queued(note_id)
                return
            if note_id is not None:
                with self.cond:
                    entry = self.pending.pop(note_id, None)
                    self.unacked[note_id] = entry or {"content": line}
                    self.turn_in_flight = True  # P1: a written note is a turn in flight
                    self._wake_locked()

    def _fail_queued(self, failed_id):
        """The stdin died: this note and every queued one is undelivered: crashed.
        The prompt and an interrupt (id None) are no notes: they fail nothing."""
        doomed = [failed_id] if failed_id is not None else []
        while True:
            try:
                rest = self.wqueue.get_nowait()
            except queue.Empty:
                break
            if rest is not None and rest[0] is not None:
                doomed.append(rest[0])
        with self.cond:
            for note_id in doomed:
                entry = self.pending.pop(note_id, None)
                self._undeliver(note_id, "crashed", entry)
            self._wake_locked()

    # ---------------------------------------------------------------- notes
    def _warn(self, message):
        sys.stderr.write("stream_driver: %s\n" % message)
        sys.stderr.flush()

    def _note_header_time(self, body):
        """The driver's time source for the header: the note's queued t when numeric,
        else right now (K10). Passed to render_note as now_t, which consults it only
        when t is not numeric."""
        stamp = body.get("t")
        return stamp if _numeric(stamp) else time.time()

    def forward_note(self, body, path, note_id, reason=None, steer=None):
        """Queue one validated note: the model-facing text is built ONLY by
        notes.render_note (one renderer for every kind, so a streamed note and a
        deferred one look the same); the stdin line carries nothing else. No other
        body key is forwarded.

        An ask gets its `seen/ask-<id>` marker BEFORE its line is queued (spec
        12.2): the reply tool only answers a question whose marker exists, so a
        note the agent never received must never look answered. A marker that
        cannot be written means the ask is NOT forwarded: the note is swept
        undelivered: marker_failed and None comes back -- the caller must
        tolerate it. `reason` goes on the note's `delivered` log line. `steer`, for an
        urgent note, is what that line says about it: urgent, interrupted and tool."""
        if self.msg_dir and body.get("kind") == "ask":
            try:
                msgdir.mark_ask_seen(self.msg_dir, note_id)
            except (msgdir.MsgError, OSError) as e:
                self._warn("cannot mark ask %s seen (%s): not forwarded" % (note_id, e))
                notes.sweep_undelivered(self.inbox, note_id, "marker_failed", path)
                return None
        content = notes.render_note(body, now_t=self._note_header_time(body),
                                    interrupted=bool(steer and steer["interrupted"]))
        line = json.dumps({"type": "user", "message": {"role": "user", "content": content}},
                          ensure_ascii=False)
        entry = {"content": content, "path": path, "body": body, "line": line,
                 "reason": reason, "steer": steer, "sent_at": time.monotonic()}
        with self.cond:
            self.pending[note_id] = entry
            self.seen_ids.add(note_id)
            self.forwarded += 1
            self.wqueue.put((note_id, line))
            self._wake_locked()
        return entry

    def _forward_pass(self):
        """One synchronous scan of new/ in time order (the poll and the DRAIN scan):
        forward what is valid, move what is not, cap what is beyond the budget. With
        the side lane on an ask is not forwarded but queued for it, budget or not. The
        oldest urgent note goes alone and first; during a steer nothing is forwarded."""
        touched, waiting = 0, []
        for path, note_id in notes.list_new(self.inbox):
            if note_id in self.seen_ids:
                continue
            try:
                body = notes.load_note(path)
            except notes.NotesError as e:
                body = None
                if isinstance(e.__cause__, OSError):   # locked for a moment, or just gone
                    tries = self.unreadable[note_id] = self.unreadable.get(note_id, 0) + 1
                    if tries < NOTE_READ_TRIES:
                        continue
            if self.side_on and body is not None and body.get("kind") == "ask":
                self._queue_side(body, path, note_id)
                touched += 1
                continue
            waiting.append((body, path, note_id))
        urgent = next((w for w in waiting if w[0] and w[0].get("urgent")), None)
        if self.steer is not None:
            waiting = []
        elif urgent and self.forwarded < self.cap:
            waiting = []
            touched += self._take_urgent(*urgent)
        for body, path, note_id in waiting:
            if self.forwarded >= self.cap:
                notes.sweep_undelivered(self.inbox, note_id, "cap", path)
                self.seen_ids.add(note_id)
                touched += 1
                continue
            if body is None:
                notes.sweep_undelivered(self.inbox, note_id, "invalid_note", path)
                self.seen_ids.add(note_id)
                touched += 1
                continue
            if self.forward_note(body, path, note_id) is None:
                # the ask's seen marker could not be written: it was swept
                # undelivered: marker_failed -- seen so the poll never retries it
                self.seen_ids.add(note_id)
            touched += 1
        if self.side_on:
            self._side_pass()
        return touched

    # ---------------------------------------------------------------- steer now
    def _claude_gone(self):
        return self.eof_seen or self.proc.poll() is not None

    def _take_urgent(self, body, path, note_id):
        """Start the steer for an urgent note, or forward it at once when there is nothing
        to stop. False when it has to wait: a result was read but not applied yet, the
        session has not started (claude would not see an interrupt), or claude is gone --
        it then stays in new/."""
        if self._claude_gone() or not (self.session_id or self._first_echo_done):
            return False
        with self.cond:
            if self._results_applied < len(self.results):
                return False
            busy = self.turn_in_flight or self.pending or self.unacked
            reason = None
            if busy and any(i["answer"] is None for i in self.interrupts.values()):
                reason = "steer_interrupt_failed: an earlier interrupt has no answer yet"
            elif busy:
                self.steer = {"note_id": note_id, "path": path, "body": body, "tries": [],
                              "deadline": time.monotonic() + self._open_wait()}
        if self.steer is None:
            self._forward_urgent(body, path, note_id, {"urgent": True, "interrupted": False},
                                 reason)
        else:
            self._advance_steer()
        return True

    def _open_wait(self):
        return min(STEER_OPEN_WAIT, self.steer_timeout)

    def _interrupt_locked(self, steer):
        """Call while holding self.cond, with a turn open: ask claude to stop it."""
        tries = steer["tries"]
        request_id = "steer-%s" % steer["note_id"]
        if tries:
            request_id += "-%d" % (len(tries) + 1)
        interrupt = self.interrupts[request_id] = {
            "note_id": steer["note_id"], "body": steer["body"], "tool": self.tool,
            "cut": None, "answer": None, "results_at": len(self.results)}
        tries.append(interrupt)
        self.steered = True
        steer.update(over=False, acked=False,
                     deadline=time.monotonic() + self.steer_timeout)
        self.wqueue.put((None, json.dumps({
            "type": "control_request", "request_id": request_id,
            "request": {"subtype": "interrupt"}})))

    def _try_state(self, steer):
        """Call while holding self.cond: (is the last interrupt settled, why it failed)."""
        last = steer["tries"][-1]
        if last["answer"] and last["answer"][0]:
            return True, last["answer"][0]
        ended = self._results_applied > last["results_at"]
        if last["cut"] or (last["answer"] and ended):
            return True, None
        now = time.monotonic()
        if last["answer"] and not steer["acked"]:
            steer.update(acked=True, deadline=now + self.steer_timeout)
        if now < steer["deadline"]:
            return False, None
        return True, "no %s in %g s" % ("result" if last["answer"] else "response",
                                        self.steer_timeout)

    def _advance_steer(self):
        """Finish the steer once no turn runs that would keep claude from the note, an
        interrupt was refused or a deadline passed: the note then goes out, whatever
        happened. After a turn's end claude opens the next one by itself when it holds
        unread notes; that one is stopped as well, or the urgent note would wait behind
        it. When claude is gone the note is left in new/, like any note that was never
        forwarded."""
        steer = self.steer
        if steer is None or self._claude_gone():
            return
        tries, why = steer["tries"], None
        with self.cond:
            if self._results_applied < len(self.results):
                return                           # judge it with everything applied
            if tries and not steer["over"]:
                settled, why = self._try_state(steer)
                if not settled:
                    return
                steer.update(over=True, deadline=time.monotonic() + self._open_wait())
            unread = bool(self.pending or self.unacked)
            if not why and self.working and len(tries) < STEER_TRIES:
                self._interrupt_locked(steer)
                return
            if not why and unread and not self.working:
                if time.monotonic() < steer["deadline"]:
                    return                       # its turn is about to open
                why = "the unread notes opened no turn"
            elif not why and self.working:
                why = "still at work after %d interrupts" % len(tries)
            if not (self.turn_in_flight or unread):
                # nothing runs that an interrupt could still cut: a later error is real
                self.interrupts = {k: v for k, v in self.interrupts.items()
                                   if v["note_id"] != steer["note_id"]}
        self.steer = None                        # first: nothing below may leave it set
        cut = next((i for i in tries if i["cut"]), None)
        extra = self._steer_extra(cut or (tries or [{"cut": None, "tool": None}])[0])
        if cut:
            extra["stopped_t"] = max(i["cut"] for i in tries if i["cut"])
        if cut and why:                          # it did stop what was running
            self._warn("steer %s: %s" % (steer["note_id"], why))
            why = None
        self._forward_urgent(steer["body"], steer["path"], steer["note_id"], extra,
                             why and "steer_interrupt_failed: %s" % why)

    @staticmethod
    def _steer_extra(interrupt):
        """What the log and activity lines say about an urgent note. What runs after
        `stopped_t` (activity only) belongs to a later turn."""
        extra = {"urgent": True, "interrupted": bool(interrupt["cut"])}
        if interrupt["cut"]:
            extra["stopped_t"] = interrupt["cut"]
        if interrupt["tool"]:
            extra["tool"] = interrupt["tool"]
        return extra

    def _forward_urgent(self, body, path, note_id, extra, reason=None):
        """forward_note; a note that cannot be forwarded is undelivered, and must neither
        stop the agent nor hold the run open."""
        try:
            self.forward_note(body, path, note_id, reason, steer=extra)
        except Exception as e:
            self._warn("urgent note %s not forwarded (%s)" % (note_id, type(e).__name__))
            self.seen_ids.add(note_id)
            self.side_given_up.add(note_id)      # even if its file cannot be moved
            with contextlib.suppress(Exception):
                self._undeliver(note_id, "internal_error", {"path": path, "body": body})

    def _claim_result(self, index):
        """Call while holding self.cond, for each result in order: the interrupts of ours
        that cut this turn. One that was not refused can cut one turn, at the latest
        the first to end after claude answered it or, unanswered, after claude read the
        note sent behind it. A later error is the agent's own. All that claude had
        answered stopped the same turn; with none answered it was the oldest."""
        self.interrupts = {k: v for k, v in self.interrupts.items()
                           if not (v["answer"] and v["answer"][0])}
        if self.results[index].get("subtype") == CUT_SUBTYPE:
            cut = [k for k, v in self.interrupts.items()
                   if v["answer"] and v["answer"][1] <= index] or list(self.interrupts)[:1]
            if cut:
                self.interrupted.add(index)
            claimed = [self.interrupts.pop(k) for k in cut]
            for interrupt in claimed:
                interrupt["cut"] = time.time()
            return claimed
        self.interrupts = {k: v for k, v in self.interrupts.items()
                           if not (v["answer"] and v["answer"][1] <= index)
                           and v["note_id"] not in self.acked_ids}
        return []

    # ---------------------------------------------------------------- notes sent again
    def _idle_deadlines(self):
        """Call while holding self.cond. {note id: when it counts as unread} for the notes
        without an echo while claude is idle, plus None: when a second copy's echo is no
        longer awaited. Empty in a run without an interrupt."""
        if (not self.steered or self.steer is not None or self.idle_since is None
                or self.working or self.echoes or self._results_applied < len(self.results)):
            return {}
        due = {note_id: max(self.idle_since, entry.get("sent_at", 0)) + self.steer_timeout
               for note_id, entry in self.unacked.items()}
        if any(holds for _text, holds in self.spare_echoes):
            due[None] = self.idle_since + self.steer_timeout
        return due

    def _repeat_notes(self):
        """Send again what an interrupt made claude lose: the note of a turn that was cut
        after reading it, and a note claude left unread. Each once; one that stays unread
        is undelivered and no longer holds the run open."""
        if not self.steered or self._claude_gone():
            return
        given_up = []
        with self.cond:
            again, self.to_repeat = self.to_repeat, []
            now = time.monotonic()
            for note_id, deadline in self._idle_deadlines().items():
                if now < deadline:
                    continue
                if note_id is None:
                    for spare in self.spare_echoes:
                        spare[1] = False
                    continue
                entry = self.unacked.pop(note_id)
                if not entry.get("resent"):
                    entry.update(resent=True, sent_at=now)
                    self.pending[note_id] = entry
                    self.wqueue.put((note_id, entry["line"]))
                    continue
                given_up.append((note_id, entry))
                # a late echo of it must not acknowledge another note
                self.spare_echoes += [[entry["content"], False]
                                      for _ in range(1 if entry.get("copy") else 2)]
                self.side_given_up.add(note_id)      # even if its file cannot be moved
            if given_up and not self.pending and not self.unacked:
                self.turn_in_flight = False
        for note_id, entry in given_up:
            self._warn("note %s was not read after an interrupt" % note_id)
            self._undeliver(note_id, "not_read_after_interrupt", entry)
        for interrupt in again:
            body = interrupt["body"]
            try:
                content = notes.render_note(body, now_t=self._note_header_time(body),
                                            interrupted=True)
            except Exception as e:
                self._warn("urgent note %s not sent again (%s)"
                           % (interrupt["note_id"], type(e).__name__))
                continue
            entry = {"content": content, "path": None, "body": body, "reason": None,
                     "steer": self._steer_extra(interrupt), "resent": True, "copy": True,
                     "sent_at": time.monotonic()}
            line = json.dumps({"type": "user",
                               "message": {"role": "user", "content": content}},
                              ensure_ascii=False)
            with self.cond:
                self.pending[interrupt["note_id"]] = entry
                self.wqueue.put((interrupt["note_id"], line))

    def _echo_holds(self, content):
        """Call while holding self.cond: (ids of the notes, spare copies) whose whole text
        an echo carries. Claude joins what waited together into one message. The longest
        text is looked for first and taken out: a note may hold newlines, or quote
        another."""
        known = [(entry.get("content"), note_id, None)
                 for note_id, entry in list(self.unacked.items()) + list(self.pending.items())]
        known += [(spare[0], None, spare) for spare in self.spare_echoes]
        rest, held = "\n%s\n" % (content or ""), []
        for k in sorted(range(len(known)), key=lambda k: -len(known[k][0] or "")):
            text = known[k][0]
            at = rest.find("\n%s\n" % text) if text else -1
            if at >= 0:
                rest = "%s\n\0\n%s" % (rest[:at], rest[at + len(text) + 2:])
                held.append(k)
        held.sort()                                  # back to the order they were written
        return ([known[k][1] for k in held if known[k][1] is not None],
                [known[k][2] for k in held if known[k][2] is not None])

    def _process_echoes(self):
        """The first echo is the prompt's (skipped, K6); each later one acknowledges every
        note it holds. One that holds none we know, or a single one in a run without an
        interrupt, acknowledges the oldest (FIFO). The results that came before an echo
        are applied before it: one of them must not end the turn this echo opens."""
        while True:
            acked = []
            with self.cond:
                self._apply_results()
                if not self.echoes:
                    return
                content = self.echoes[0][0]
                held, spares = self._echo_holds(content)
                if not self._first_echo_done and not held:
                    self._first_echo_done = True
                    self.echoes.pop(0)
                    if content is not None and content != self.prompt:
                        self._warn("prompt echo does not match what was written")
                    continue
                if not spares and (not held or (len(held) == 1 and not self.steered)):
                    held = list(self.unacked)[:1]
                if any(note_id in self.pending for note_id in held) or (
                        self.pending and not held and not spares):
                    return                         # the writer is mid-write: retry
                self._first_echo_done = True
                self.echoes.pop(0)
                if not held and not spares:
                    self._warn("echo with nothing unacknowledged: ignored")
                    continue
                self.idle_since = None
                for spare in spares:               # it opens a turn, but is no new note
                    self.spare_echoes.remove(spare)
                # P1: an echo is a turn in flight too. That of a second copy is none after
                # the close: it must not turn a finished answer into an error
                self.turn_in_flight = bool(held) or self.turn_in_flight or not self.closing
                for note_id in held:
                    entry = self.unacked.pop(note_id)
                    if content is not None and entry.get("content", "") not in content:
                        self._warn("echo content mismatch for %s: acknowledging FIFO anyway"
                                   % note_id)
                    if entry.get("resent") and not entry.get("copy"):
                        self.spare_echoes.append([entry["content"], True])
                    if note_id not in self.acked_ids:
                        self.acked_ids.append(note_id)
                    acked.append((note_id, entry))
            for note_id, entry in acked:
                self._deliver(note_id, entry)

    def _deliver(self, note_id, entry):
        """The delivered log line, the main-note count, the activity line and the
        move to delivered/. At this echo a `note` or `ask` from main bumps
        `seen/main-count` (spec 12.2 -- a missing kind is a phase 1 note); a
        `share` or `harness` note counts for nothing. The count is the driver's
        own bookkeeping: a failed bump warns once and never fails the delivery. The
        second copy of a note that was read already is logged, not counted."""
        body = entry.get("body") or {}
        if self.msg_dir and not entry.get("copy"):
            kind = body.get("kind")
            if kind is None:
                kind = "note"
            if kind == "note" or kind == "ask":
                try:
                    msgdir.bump_main_count(self.msg_dir)
                except (msgdir.MsgError, OSError) as e:
                    if not self._main_warned:
                        self._main_warned = True
                        self._warn("main-count not bumped (%s)" % e)
        reason, steer = entry.get("reason"), entry.get("steer") or {}
        sender, text_len = self._log_state(
            note_id, body, "delivered", reason,
            {k: v for k, v in steer.items() if k in notes.LOG_EXTRA_KEYS})
        if self.activity:
            event = {"t": notes._now_t(), "ev": "note", "id": note_id, "from": sender,
                     "len": text_len}
            event.update(steer)
            if steer and reason:
                event["steer_failed"] = reason.split(": ", 1)[1]
            with contextlib.suppress(OSError):
                notes.append_jsonl(self.activity, event)
        self._move_delivered(note_id, entry.get("path"))

    def _log_state(self, note_id, body, state, reason, extra=None):
        """One log line for a note whose body we hold; returns its (sender, text_len)."""
        to_addr = body.get("to") if isinstance(body.get("to"), str) else ""
        sender = body.get("from") if isinstance(body.get("from"), str) else "main"
        text_len = len(body.get("text") or "")
        try:
            notes.log_note(self.inbox, note_id, to_addr, sender, state, reason=reason,
                           text_len=text_len, extra=extra)
        except OSError as e:
            # A log that cannot be written (a symlinked notes.jsonl, a full disk) must
            # not undo a real delivery: warn, and let the move and the record proceed.
            self._warn("%s log failed for %s (%s)" % (state, note_id, e))
        return sender, text_len

    def _move_delivered(self, note_id, path):
        if path and os.path.exists(path):
            dst = os.path.join(self.inbox, notes.DELIVERED, "%s.json" % note_id)
            if not notes.move_note(path, dst):
                self._warn("could not move %s to delivered/ (delivered once, seen)" % note_id)

    def _undeliver(self, note_id, reason, entry):
        """A note the driver touched but never saw echoed: log it and move the file. One
        whose first copy was read stays delivered."""
        if note_id in self.acked_ids:
            return
        if entry is None:
            entry = {}
        path = entry.get("path")
        if path:
            dst = os.path.join(self.inbox, notes.UNDELIVERED, "%s.json" % note_id)
            notes.move_note(path, dst)
            to_addr, text_len = notes.note_meta(dst) if os.path.exists(dst) else ("", 0)
        else:
            to_addr, text_len = "", 0
        body = entry.get("body") or {}
        sender = body.get("from") if isinstance(body.get("from"), str) else "main"
        try:
            notes.log_note(self.inbox, note_id, to_addr, sender, "undelivered",
                           reason=reason, text_len=text_len)
        except OSError as e:
            self._warn("undelivered log failed for %s (%s)" % (note_id, e))

    # ---------------------------------------------------------------- asks on the side
    def _queue_side(self, body, path, note_id):
        self.seen_ids.add(note_id)
        self.side_queue.append({"id": note_id, "body": body, "path": path,
                                "since": time.monotonic()})

    def _side_session(self):
        """The session a side call forks: the live one, before `system/init` the one
        claude was told to resume, else None."""
        return self.session_id or side_ask.resume_id(self.claude_argv)

    def _side_pass(self, ended=False):
        """Settle the side calls that finished, then start the waiting ones there is
        room for. `ended`: claude is gone, so no session id will come any more."""
        with self.cond:
            done, self.side_done = self.side_done, []
        if self.steer is None:
            held, self.side_held = self.side_held, []
            for entry, reason in held:
                self._side_step(self._fail_side, entry, reason)
        for note_id, answer, reason in done:
            entry = self.side_running.pop(note_id, None)
            if entry is not None:
                self._side_step(self._settle_side, entry, answer, reason)
        if self.side_stopped:
            return
        while self.side_queue and len(self.side_running) < self.side_max:
            session = self._side_session()
            waited = time.monotonic() - self.side_queue[0]["since"]
            if session:
                self._side_step(self._start_side, self.side_queue.popleft(), session)
            elif ended or waited > self.side_timeout:
                self._side_step(self._fail_side, self.side_queue.popleft(), "no session yet")
            else:
                return

    def _side_step(self, step, entry, *args):
        """Run one step for one ask. An unexpected error fails that ask alone: it must
        never reach _machine, where it would stop the agent."""
        try:
            step(entry, *args)
        except Exception as e:
            self._warn("side ask %s: internal error (%s)" % (entry["id"], type(e).__name__))
            if entry["id"] in self.side_answered:
                return                           # only the bookkeeping after it failed
            try:
                self._fail_side(entry, "internal error")
            except Exception as again:
                self._warn("side ask %s: left in new/ (%s)"
                           % (entry["id"], type(again).__name__))
                self.side_given_up.add(entry["id"])

    def _start_side(self, entry, session):
        note_id, body = entry["id"], entry["body"]
        prompt = side_ask.side_prompt(body["text"], notes.queued_via(self.inbox, note_id),
                                      self._note_header_time(body))
        if os.name == "nt" and self.side_job is None:
            self.side_job = _Job()           # a terminated driver runs no handler
        self._log_state(note_id, body, "queued", "side")
        entry["thread"] = threading.Thread(
            target=self._side_worker, daemon=True,
            args=(note_id, side_ask.side_argv(self.claude_argv, session), prompt))
        try:
            entry["thread"].start()
        except RuntimeError:                 # "can't start new thread"
            self._fail_side(entry, "cannot start")
            return
        self.side_running[note_id] = entry   # its outcome is only read on this thread

    def _side_worker(self, note_id, argv, prompt):
        """A worker thread: run the fork and hand its outcome to the main thread, which
        waits for one -- so whatever goes wrong here must still become an outcome."""
        answer = reason = None
        try:
            answer = side_ask.run(argv, prompt, self.side_timeout,
                                  on_spawn=lambda proc: self._side_spawned(note_id, proc))
        except side_ask.SideError as e:
            reason = e.reason
        except Exception as e:
            reason = type(e).__name__
        with self.cond:
            self.side_procs.pop(note_id, None)
            self.side_done.append((note_id, answer, reason))
            self._wake_locked()

    def _side_spawned(self, note_id, proc):
        """run()'s on_spawn, called again for each retry. A process that starts after
        _stop_side took its list is not on it: raising makes run() kill it."""
        if self.side_job is not None:
            self.side_job.add(proc._handle)
        with self.cond:
            self.side_procs[note_id] = proc
            stopped = self.side_stopped
        if stopped:
            raise side_ask.SideError("stopped")

    def _stop_side(self):
        """Kill every running side call and let no new one live."""
        with self.cond:
            self.side_stopped = True
            procs = list(self.side_procs.values())
        for proc in procs:
            side_ask.kill(proc)

    def _join_side(self):
        """After _stop_side: give the workers time to see their process die, or to come
        out of a retry's sleep and find they were stopped. Bounded, never a hang."""
        deadline = time.monotonic() + side_ask.RETRY_WAIT + 1
        for entry in self.side_running.values():
            entry["thread"].join(max(0.0, deadline - time.monotonic()))

    def _settle_side(self, entry, answer, reason):
        """Publish one answer, or treat the ask as failed. A reply that is already there
        (publish_reply says False) means the ask is answered all the same."""
        note_id = entry["id"]
        if answer is None:
            self._fail_side(entry, reason)
            return
        for name, value in answer["usage"].items():
            if _numeric(value):
                self.side_usage[name] = self.side_usage.get(name, 0) + value
        try:
            msgdir.publish_reply(self.msg_dir, note_id, answer["text"].strip(), via="side")
        except (msgdir.MsgError, OSError) as e:
            self._warn("cannot publish the side answer (%s)" % e)
            self._fail_side(entry, "reply not published")
            return
        self.side_answered.add(note_id)
        self._log_state(note_id, entry["body"], "delivered", "side")
        self._move_delivered(note_id, entry["path"])

    def _fail_side(self, entry, reason):
        """No answer from the side. While the agent works the ask goes to it like any
        other note. When it is idle the ask stays in new/ and no longer holds the run
        open; when claude is gone (or we are stopping) it just stays."""
        note_id, path = entry["id"], entry["path"]
        if self.steer is not None and not self._claude_gone():
            self.side_held.append((entry, reason))      # the urgent note goes first
            return
        self._warn("side ask %s failed: %s" % (note_id, reason))
        if reason != "timeout" and not self.side_stopped:
            self.side_lost = True                      # it died by itself, or was killed
        if self.side_stopped or self._claude_gone():
            return
        if not self._agent_busy():
            self.side_given_up.add(note_id)
        elif self.forwarded >= self.cap:
            notes.sweep_undelivered(self.inbox, note_id, "cap", path)
        else:
            self.forward_note(entry["body"], path, note_id, "side_ask_failed: %s" % reason)

    def _agent_busy(self):
        """True while a turn is in flight, a note is on its way to start one or a steer
        is under way. A result the reader appended but _apply_results has not seen yet
        ends the turn already."""
        with self.cond:
            unread = self._results_applied < len(self.results)
            return bool(self.steer or self.pending or self.unacked
                        or (self.turn_in_flight and not unread))

    def _side_left(self):
        """Seconds that side asks may still hold the run open; None (and the clock is
        reset) while the agent is busy."""
        if self._agent_busy():
            self.side_idle_since = None
            return None
        if self.side_idle_since is None:
            self.side_idle_since = time.monotonic()
        return self.side_idle_since + self.side_timeout - time.monotonic()

    def _note_waiting(self):
        """True when new/ holds something this driver has not handled that is no ask."""
        return any(note_id not in self.seen_ids and self._load_ask(path) is None
                   for path, note_id in notes.list_new(self.inbox))

    def _give_up_side(self):
        """The hold ran out: publish what is already answered, leave the rest in new/."""
        self._warn("side asks held the run for %g s: leaving the unanswered ones"
                   % self.side_timeout)
        self._stop_side()
        self._side_pass()

    def _finish_side(self):
        """Claude has exited: answer the asks that still wait, from the ended session,
        until none is left, the hold runs out or a signal arrives. Other notes are not
        touched."""
        if self.side_idle_since is None:         # it may have died in the middle of a turn
            self.side_idle_since = time.monotonic()
        while self.signum is None and not self.side_stopped:
            with self.cond:
                seen = self._wake                # before consuming, as in _machine
            for path, note_id in notes.list_new(self.inbox):
                body = None if note_id in self.seen_ids else self._load_ask(path)
                if body is not None:
                    self._queue_side(body, path, note_id)
            left = self.side_idle_since + self.side_timeout - time.monotonic()
            if left <= 0 and (self.side_queue or self.side_running):
                self._give_up_side()
                return
            self._side_pass(ended=True)
            if not self.side_queue and not self.side_running:
                return
            self._hold_record(left)
            with self.cond:
                self.cond.wait_for(lambda: self._wake != seen
                                   or self.signum is not None,
                                   min(self.poll_interval, left))

    @staticmethod
    def _load_ask(path):
        """The body of a valid ask, else None."""
        try:
            body = notes.load_note(path)
        except notes.NotesError:
            return None
        return body if body.get("kind") == "ask" else None

    def _finalize_notes(self):
        """At exit the driver handles only the notes it touched (K4): forwarded but not
        echoed -> undelivered: crashed. With --defer-on-end, untouched new/ notes are
        logged deferred and LEFT; without it, new/ is left alone entirely. With the side
        lane on an ask is never deferred: it needs no agent."""
        with self.cond:
            stuck = dict(self.unacked)
            queued = dict(self.pending)
            self.unacked.clear()
            self.pending.clear()
        for note_id, entry in list(queued.items()) + list(stuck.items()):
            self._undeliver(note_id, "crashed", entry)
        if self.defer_on_end:
            for path, note_id in notes.list_new(self.inbox):
                if note_id in self.seen_ids or (self.side_on and self._load_ask(path)):
                    continue
                to_addr, text_len = notes.note_meta(path)
                try:
                    notes.log_note(self.inbox, note_id, to_addr, "main", "deferred",
                                   text_len=text_len)
                except OSError as e:
                    self._warn("deferred log failed for %s (%s)" % (note_id, e))

    # ---------------------------------------------------------------- close & kill
    def _apply_results(self):
        """P1: each result the reader appended clears `turn_in_flight` ONLY when the
        writer queue and the echo-waiting set are both empty at that moment. A result
        that came after an echo still unread waits for it."""
        with self.cond:
            ready = self.echoes[0][1] if self.echoes else len(self.results)
            while self._results_applied < ready:
                claimed = self._claim_result(self._results_applied)
                self._results_applied += 1
                self.idle_since = time.monotonic()
                if not self.pending and not self.unacked:
                    self.turn_in_flight = False
                    if self.steer is None:       # stopped, with nothing to go on with
                        self.to_repeat += [i for i in claimed
                                           if i["note_id"] in self.acked_ids]

    def _state(self):
        # An ask we are done with must not hold the run open: one we gave up on, or an
        # answered one whose file could not be moved.
        new = any(note_id not in self.side_answered and note_id not in self.side_given_up
                  for _path, note_id in notes.list_new(self.inbox))
        with self.cond:
            return {"turn_in_flight": self.turn_in_flight,
                    "pending": bool(self.pending or self.steer),
                    "unacked": bool(self.unacked
                                    or any(holds for _text, holds in self.spare_echoes)),
                    "new": new}

    def _machine(self):
        """The P1 state machine: RUNNING_TURN <-> DRAIN <-> CLOSING."""
        prompt_line = json.dumps({"type": "user",
                                  "message": {"role": "user", "content": self.prompt}},
                                 ensure_ascii=False)
        self.wqueue.put((None, prompt_line))                  # the prompt: first in, always
        while True:
            if self.signum is not None:
                return
            with self.cond:
                seen = self._wake            # snapshot BEFORE consuming: any event the
                                             # reader/writer/signals raise after it makes
                                             # the wait_for below return at once, so a
                                             # notify can never land in the gap between
                                             # the checks and the sleep
            self._process_echoes()                       # both in the order they arrived:
            self._apply_results()                        # P1 reads the flags at each result
            self._advance_steer()
            self._repeat_notes()
            left = self._side_left() if self.side_on else None
            self._hold_record(left)
            if (left is not None and left <= 0 and self._state()["new"]
                    and not self._note_waiting()):
                self._give_up_side()
                return
            if self._forward_pass():
                continue
            if close_policy(self._state()):
                if self.grace > 0 and not self._graced:
                    self._graced = True
                    with self.cond:
                        self.cond.wait_for(lambda: self._wake != seen
                                           or self.signum is not None, self.grace)
                    continue
                return
            self._graced = False
            if self.proc.poll() is not None or self.eof_seen:
                # A closed stdout can never emit another result or echo, so the turn
                # is over: returning lets run() close stdin (_close_stdin), which also
                # unblocks a child whose own exit waits on its stdin (the Windows
                # hang: claude finished writing, then stalled in os._exit until stdin
                # closed -- and stdin only closed after _machine returned). eof_seen is
                # set under self.cond; reading the bool plainly is fine.
                self.reader.join(2.0)                          # drain the last lines first:
                return                                         # late results and echoes
            limits = [self.poll_interval]
            if left is not None:
                limits.append(left)
            if self.steer is not None:
                limits.append(self.steer["deadline"] - time.monotonic())
            with self.cond:
                limits += [due - time.monotonic() for due in self._idle_deadlines().values()]
                self.cond.wait_for(lambda: self._wake != seen
                                   or self.signum is not None, max(min(limits), 0))

    def _close_stdin(self):
        """CLOSING: drain the writer, then close claude's stdin; the reader keeps
        draining stdout to EOF and merges any late result (it is a plain append)."""
        self.wqueue.put(None)
        if self.writer is not None:
            self.writer.join(5.0)
        with self.cond:
            leftover = dict(self.pending)
            self.pending.clear()
        for note_id, entry in leftover.items():               # writer died with them queued
            self._undeliver(note_id, "crashed", entry)
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()

    def _kill_group(self):
        """POSIX: killpg SIGTERM, at most 2 s, then killpg SIGKILL (claude owns its own
        session, so the pgid is its pid: the WHOLE subtree goes, spawn_child decoys
        included). Windows: close the Job Object handle (KILL_ON_JOB_CLOSE)."""
        if self.proc is None:
            return
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            deadline = time.time() + KILL_WAIT
            while time.time() < deadline and self.proc.poll() is None:
                time.sleep(0.05)
            if self.proc.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
        else:
            if self.job is not None:
                self.job.kill()
            with contextlib.suppress(Exception):
                self.proc.kill()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=2)

    def _on_signal(self, signum, _frame):
        if self.signum is None:
            self.signum = signum
            self._stop_side()
            self._kill_group()
            with self.cond:
                self._wake_locked()

    # ---------------------------------------------------------------- raw & exit
    def _write_raw(self, text):
        tmp = "%s.tmp.%d" % (self.raw_path, os.getpid())
        folder = os.path.dirname(self.raw_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(text.encode("utf-8", "replace"))
        os.replace(tmp, self.raw_path)

    def _hold_record(self, left):
        """While side asks alone hold the run open (`left` is not None) the finished
        record is already in $RAW, marked `side_hold`: whoever kills the driver now loses
        side answers, not the agent's. A new turn takes it back: a crash is one again."""
        with contextlib.suppress(OSError):           # the end writes it in any case
            if left is None:
                if self.raw_held:
                    self._write_raw("")
                    self.raw_held = 0                # only now: a failed write is repeated
            elif ((self.side_queue or self.side_running) and self.results
                  and self._results_applied == len(self.results)     # else: the next pass
                  and self.raw_held != len(self.results)):
                self._finalize_raw(held=True)
                self.raw_held = len(self.results)

    def _finalize_raw(self, held=False):
        """Write $RAW per the crash rules: a record only when a result arrived; an
        EMPTY file when claude ran but never produced one; nothing before the spawn.
        `held`: the agent had finished and only side asks kept the run open."""
        if not self.spawned:
            return
        if self.results:
            # a turn we cut with none after it: the agent was stopped and never went on
            in_flight = self.turn_in_flight or len(self.results) - 1 in self.interrupted
            rec = merge_results(self.results, len(self.acked_ids), self.acked_ids,
                                side_asks=len(self.side_answered),
                                side_usage=self.side_usage, interrupted=self.interrupted)
            if in_flight:
                rec["is_error"] = True
                rec["subtype"] = "error_during_turn"
            elif held:
                rec["side_hold"] = True
            self._write_raw(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        else:
            self._write_raw("")

    def _exit_code(self):
        rc = self.proc.returncode if self.proc is not None else 1
        if rc is None:
            rc = 1
        code = 128 + (-rc) if rc < 0 else rc
        if self.results:
            return code                       # claude's own code, clean or not
        if code in (EXIT_NOEXEC, EXIT_NOFILE) and self.stdout_bytes == 0:
            return code                       # K7: never ran -> the retry path's codes
        if code in (EXIT_NOEXEC, EXIT_NOFILE, 0, 124, 137):
            return 1                          # P4: ran, produced nothing usable
        return code

    # ---------------------------------------------------------------- run
    def run(self, claude_argv):
        try:                                          # handlers BEFORE the spawn: a
            signal.signal(signal.SIGTERM, self._on_signal)   # SIGTERM that lands during
            signal.signal(signal.SIGINT, self._on_signal)    # the spawn must still take
        except (ValueError, OSError, AttributeError, RuntimeError):
            pass                                      # claude down (killpg, or the
                                                      # machine's signum check + finally)
        try:
            self._spawn(claude_argv)
        except FileNotFoundError as e:
            self._warn("%s" % e)
            return EXIT_NOFILE                 # $RAW untouched: today's retry path works
        except PermissionError as e:
            self._warn("cannot execute claude (%s)" % e)
            return EXIT_NOEXEC
        except OSError as e:
            self._warn("cannot start claude (%s)" % e)
            return EXIT_NOEXEC
        self.reader = threading.Thread(target=self._reader_loop, daemon=True)
        self.writer = threading.Thread(target=self._writer_loop, daemon=True)
        self.reader.start()
        self.writer.start()
        clean = False
        try:
            self._machine()
            self.closing = True
            if self.signum is None:
                self._close_stdin()
                with contextlib.suppress(Exception):
                    # Bounded: a child that still will not exit after its stdin closed
                    # must not hang us either -- the timeout (or any wait error) falls
                    # through to the finally's _kill_group().
                    self.proc.wait(timeout=KILL_WAIT * 5)
            clean = True
        except Exception as e:                      # abnormal finally: never leak claude
            self._warn("internal error (%s): stopping claude" % e)
        finally:
            if not clean:
                self._stop_side()
            if self.proc.poll() is None:
                self._kill_group()
            if self.reader is not None:
                self.reader.join(READER_JOIN)
            if self.writer is not None:
                self.writer.join(READER_JOIN)
        if clean:                                  # what claude wrote at the very end
            try:
                self._process_echoes()
                self._apply_results()
            except Exception as e:
                self._warn("internal error (%s): some last events are not counted" % e)
        if self.side_on and clean:
            try:
                self._finish_side()
            except Exception as e:                 # never skip the finished record
                self._warn("internal error (%s): stopping the side asks" % e)
            self._stop_side()                      # kills nothing unless that failed
        try:
            self._finalize_notes()
        except OSError as e:                       # a hostile/cooperating-less inbox must
            self._warn("note finalization failed (%s)" % e)   # never skip the finished
        try:                                       # claude's record -- $RAW is the
            # contract run_claude reads
            # A killer may take the side call first and us last (`timeout` of a current
            # Git for Windows does): a lost side ask in the hold may be the stop itself.
            self._finalize_raw(held=0 < self.raw_held == len(self.results)
                               and (self.signum is not None or self.side_lost))
        except OSError as e:
            self._warn("cannot write $RAW %s (%s)" % (self.raw_path, e))
        self._join_side()                          # last: $RAW must not wait for it
        if self.signum is not None:
            return 128 + self.signum
        return self._exit_code()


def main(argv=None):
    if os.name == "nt":                            # bash reads our lines: never a \r (K8)
        for stream in (sys.stdout, sys.stderr):    # --dry-run on stdout, _warn on stderr
            with contextlib.suppress(Exception):
                stream.reconfigure(newline="\n")
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        sys.stderr.write("usage: stream_driver.py --inbox DIR --prompt-file F --raw RAW "
                         "[--defer-on-end] [--bash BASH] [--msg-dir DIR] -- <claude argv...>\n")
        return 2
    split = argv.index("--")
    parser = argparse.ArgumentParser(prog="stream_driver.py", add_help=False)
    parser.add_argument("--inbox", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--raw", required=True)
    parser.add_argument("--defer-on-end", action="store_true")
    parser.add_argument("--bash")
    parser.add_argument("--msg-dir")
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args(argv[:split])
    claude_argv = argv[split + 1:]
    if os.name == "nt":                            # bash hands us \r on every line (K8)
        claude_argv = [a.rstrip("\r") for a in claude_argv]
    if not claude_argv:
        sys.stderr.write("stream_driver: no claude argv after --\n")
        return 2
    if opts.dry_run:
        deferred = " --defer-on-end" if opts.defer_on_end else ""
        sys.stdout.write("# stream: lib/stream_driver.py --inbox %s --prompt-file %s "
                         "--raw %s%s -- %s\n" % (opts.inbox, getattr(opts, "prompt_file"),
                                                 opts.raw, deferred,
                                                 " ".join(claude_argv + STREAM_FLAGS)))
        return 0
    try:
        with open(getattr(opts, "prompt_file"), "rb") as fh:
            prompt = fh.read().decode("utf-8", "replace")
    except OSError as e:
        sys.stderr.write("stream_driver: cannot read the prompt file (%s)\n" % e)
        return 2
    driver = Driver(opts.inbox, prompt, opts.raw, defer_on_end=opts.defer_on_end,
                    bash=getattr(opts, "bash", None), msg_dir=getattr(opts, "msg_dir", None))
    return driver.run(claude_argv)


if __name__ == "__main__":
    sys.exit(main())
