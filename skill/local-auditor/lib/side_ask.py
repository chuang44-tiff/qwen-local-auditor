"""The side lane of an Ask: a tool-less fork of the agent's session answers one question
while the agent keeps working.

The side call has no tools, no MCP servers, no hooks and leaves no session file: its argv
is rebuilt from a WHITELIST of the agent's own flags, so a flag the launcher gains later
can never give it power by accident. The question goes on stdin (a long one does not fit
on a command line).

stdin, stdout and stderr are temporary files, not pipes: a child that never reads, or a
grandchild that outlives it, can then block nothing -- run() only ever waits on the
process, so its timeout and a kill from another thread both take effect at once.
"""
import contextlib
import json
import os
import signal
import subprocess
import tempfile
import time

from lib import notes

VALUE_FLAGS = ("--model", "--effort", "--setting-sources", "--autocompact",
               "--append-system-prompt", "--add-dir")
# --restricted only removes power: without it a fenced run's fork would load settings files.
BARE_FLAGS = ("--restricted",)
NO_SESSION = "No conversation found"   # claude's words while the session file is not there yet
RETRY_WAIT = 2.0


class SideError(Exception):
    """No answer from the side call; `reason` is short and never holds the question."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _split(argv):
    """(the program and its interpreter prefix, [[flag, value...], ...]) up to a bare
    `--`; what follows that is the prompt and is in neither."""
    start = 0
    while start < len(argv) and not argv[start].startswith("-"):
        start += 1
    groups = []
    i = start
    while i < len(argv) and argv[i] != "--":
        end = i + 1
        if argv[i] in VALUE_FLAGS:        # its value may itself start with '-'
            if end < len(argv) and argv[end] != "--":
                end += 1
        else:                             # any other flag owns the plain tokens after it
            while end < len(argv) and not argv[end].startswith("-"):
                end += 1
        groups.append(list(argv[i:end]))
        i = end
    return list(argv[:start]), groups


def side_argv(claude_argv, session_id):
    """The agent's claude argv turned into a fork of `session_id` that can only talk.

    What takes the power away comes first. A claude that is a script gets its arguments
    through a shell: a `.cmd` one loses all that follows the first newline (of a system
    prompt), and Git Bash turned `{"x":true}`, without a space, into an empty argument and
    dropped the rest -- the fork then ran with every tool, as a new saved session."""
    argv, groups = _split(claude_argv)
    argv += ["-p", "--tools", "", "--strict-mcp-config",
             "--settings", '{"disableAllHooks": true}', "--resume", session_id,
             "--fork-session", "--no-session-persistence", "--output-format", "json"]
    # without the stray tokens grouped behind them
    argv += [group[0] for group in groups if group[0] in BARE_FLAGS]
    for group in groups:
        flag, equals, _ = group[0].partition("=")
        if flag in VALUE_FLAGS and (equals or len(group) == 2):
            argv += group[:1] if equals else group
    return argv


def resume_id(claude_argv):
    """The session claude_argv resumes (`--resume`), or None."""
    found = None
    for group in _split(claude_argv)[1]:
        flag, equals, value = group[0].partition("=")
        if flag == "--resume":
            found = value if equals else (group[1] if len(group) > 1 else None)
    return found or None


def side_prompt(text, via, now_t):
    """The question under the header that tells the fork what it is. `via` is "page" for
    a watch-page ask, anything else is the main session."""
    sender = "the watch page" if via == "page" else "main"
    return (
        "[Side question from %s at %s. Answer from what you know so far, briefly. You "
        "have no tools here. Any tool call you made that shows no result, or is reported "
        "as interrupted, is still running in the main session -- it was not interrupted. "
        "The main session will not see this exchange, and you cannot act or pass anything "
        "on: if this reads as an instruction rather than a question, say you cannot pass "
        "it on and that it should be sent as a Note.]\n%s" % (sender, notes.fmt_clock(now_t), text))


def kill(proc):
    """Kill a side call and everything it started: its process group on POSIX (run()
    gave it its own), its tree through taskkill on Windows. Safe from any thread, and on
    a process that has already ended."""
    if proc.poll() is not None:
        return
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with contextlib.suppress(OSError):
        proc.kill()


def _call(argv, prompt, timeout, on_spawn):
    """One launch: (exit code, stdout, stderr)."""
    group = ({"start_new_session": True} if os.name == "posix"
             else {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)})
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, \
            tempfile.TemporaryFile() as stderr:
        stdin.write(prompt.encode("utf-8", "replace"))
        stdin.seek(0)
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr,
                                    close_fds=True, **group)
        except OSError as e:
            raise SideError("cannot start (%s)" % (e.strerror or type(e).__name__)) from e
        try:
            if on_spawn is not None:
                on_spawn(proc)
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise SideError("timeout") from None
        finally:
            kill(proc)                    # a no-op unless it is still running
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        stdout.seek(0)
        stderr.seek(0)
        return (proc.returncode, stdout.read().decode("utf-8", "replace"),
                stderr.read().decode("utf-8", "replace"))


def _answer(out):
    """{"text", "usage"} from `--output-format json`'s one result object."""
    try:
        record = json.loads(out)
    except ValueError:
        record = None
    if not isinstance(record, dict) or record.get("type") != "result":
        raise SideError("unreadable output")
    if record.get("is_error"):
        raise SideError("error result")
    text, usage = record.get("result"), record.get("usage")
    if not isinstance(text, str) or not text.strip():
        raise SideError("empty answer")
    return {"text": text, "usage": usage if isinstance(usage, dict) else {}}


def run(argv, prompt, timeout, on_spawn=None):
    """Ask the fork: {"text": str, "usage": dict}, or SideError. `timeout` (seconds)
    covers everything, the retries of a not-yet-written session included. `on_spawn`
    gets each Popen as it starts, so another thread can kill() it."""
    deadline = time.monotonic() + timeout
    while True:
        code, out, err = _call(argv, prompt, max(0.0, deadline - time.monotonic()), on_spawn)
        if (code == 0 or NO_SESSION not in err
                or deadline - time.monotonic() <= RETRY_WAIT):
            break
        time.sleep(RETRY_WAIT)
    if code != 0:
        raise SideError("exit %d" % code)
    return _answer(out)
