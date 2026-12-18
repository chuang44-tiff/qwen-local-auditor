"""The build team's child agents: argv and env, launch and stop, one turn's record.

One coder and one judge per part, plus a planner: every child is a qwen-agent call
built here and run in its own process group, so `stop_all` ends the whole tree with a
SIGTERM and, after STOP_GRACE seconds, a SIGKILL to the group -- a sleeping grandchild
never outlives the team (the same pattern lib/swarm.py runs its units by, and it
reuses that module's group helpers).

A child runs confined: qwen-agent --confined with a typed toolset, scoped grants and
ONE settings file every team child shares -- <root>/agents/team.settings.json, written
once per Launcher from fences.team_deny_settings, sealed at 0600 through a tmp file and
os.replace. The coder's grants are its part's owned paths plus `Bash(qwen-test:*)`;
the judge edits nothing but its candidate directory; the planner is read-only and runs
unconfined, because it needs no grants beyond the read trio.

The environment carries the child's pins (QA_TEAM_CHILD and the QA_PIN_* names the
launcher reads before its config file is eval'd), so a child's own config can neither
swap the test command nor move where worktrees are made. Inherited inbox and messaging
names go first: a child sees only the inbox its turn was given.

A turn's stdout is qwen-agent --json: one record, possibly after other lines. Its
usage feeds the budget (cache READS counted apart, cache CREATION counted as input),
its session_id feeds Sessions -- which reuses a session per (role, part) and never
across roles: a coder's context is not the judge's, and a session that failed to
resume is dropped, not retried blindly.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass

from lib.builders.history import transcript_dir
from lib.swarm import STOP_GRACE, _term_group
from lib.testrun import _kill_group  # the whole tree on Windows too (taskkill /T)
from lib.swarm_engine import fences
from lib.watch_hook import ctx_from_transcript

WINDOWS_STOP_GRACE = 2     # seconds a stopped child gets on Windows before the tree kill

ROLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roles")


@dataclass
class Turn:
    rc: int
    session: str
    result: str
    tokens_in: int
    tokens_out: int
    cache_read: int
    denied: list
    timed_out: bool


def _usage_int(usage, key):
    try:
        return int((usage or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0


def parse_turn(rc: int, stdout: str) -> Turn:
    """The record a qwen-agent --json call left on stdout, read for the team. The
    real agent prints ONE pretty-printed JSON object over many lines (indent 2),
    possibly after other lines such as a `watch: <url>` line. The record is looked
    for in this order and the first shape that yields a dict wins: `json.loads` on
    the whole text (what lib/supervisor.py and lib/swarm.py do with the same
    child's output); the text from the LAST line that starts with `{` at column 0
    to the end, parsed as one object; the per-line scan (the LAST line that parses
    as an object). A cache READ is not new input (it is billed apart,
    like the watch's usage line does) while a cache CREATION is: tokens_in counts
    input plus cache creation, cache_read rides its own field. permission_denials,
    when the record carries it, names the tools the child reached for and could not
    use. rc 5 with nothing to parse is the agent's own timeout exit: a timed_out
    Turn with no session, so the caller's Sessions entry is not poisoned by it;
    unparseable output at any other rc is the empty Turn, never a guess."""
    text = stdout or ""
    rec = None
    with contextlib.suppress(ValueError):
        whole = json.loads(text)
        if isinstance(whole, dict):
            rec = whole
    if rec is None:
        idx = text.rfind("\n{")
        tail = text[idx + 1:] if idx >= 0 else (text if text.startswith("{") else None)
        if tail is not None:
            with contextlib.suppress(ValueError):
                obj = json.loads(tail)
                if isinstance(obj, dict):
                    rec = obj
    if rec is None:
        for line in text.splitlines():
            try:
                cand = json.loads(line)
            except ValueError:
                continue
            if isinstance(cand, dict):
                rec = cand
    if rec is None:
        if rc == 5:
            return Turn(rc, "", "", 0, 0, 0, [], True)
        return Turn(rc, "", "", 0, 0, 0, [], False)
    usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
    denied = [d.get("tool_name") for d in rec.get("permission_denials") or []
              if isinstance(d, dict) and isinstance(d.get("tool_name"), str)]
    result = rec.get("result") if isinstance(rec.get("result"), str) else ""
    return Turn(rc, rec.get("session_id") or "", result,
                _usage_int(usage, "input_tokens") + _usage_int(usage, "cache_creation_input_tokens"),
                _usage_int(usage, "output_tokens"), _usage_int(usage, "cache_read_input_tokens"),
                denied, False)


class Launcher:
    """Every team child's argv and process, from one root. The settings file is the
    Launcher's ONE write: built once here at <root>/agents/team.settings.json and
    named by every confined child's --settings-extra, so a mid-run rewrite can never
    split one team run's children over two deny blocks."""

    def __init__(self, agent_cmd: list, root: str, user_repo: str, turn_timeout: int,
                 judge_timeout: int, roles_dir: str | None = None):
        self.agent_cmd = list(agent_cmd)
        self.root = str(root)
        self.user_repo = str(user_repo)
        self.turn_timeout = turn_timeout
        self.judge_timeout = judge_timeout
        self.roles_dir = str(roles_dir) if roles_dir else ROLES_DIR
        self.settings_path = self._write_settings()
        self._lock = threading.Lock()
        self._live = set()
        self._stopping = threading.Event()

    def _write_settings(self) -> str:
        """The team's shared deny block, atomically: a half-written settings file is
        never what a child merges (0600: the block names the layout of the run)."""
        d = os.path.join(self.root, "agents")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "team.settings.json")
        fd, tmp = tempfile.mkstemp(dir=d, prefix="team.settings.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(fences.team_deny_settings(self.root, self.user_repo), fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise
        return path

    # ------------------------------------------------------------------ argv
    def _role(self, name: str) -> str:
        return os.path.join(self.roles_dir, "team-%s.md" % name)

    def _confined_argv(self, role: str, toolset: str, grants: str, timeout: int,
                       cwd: str, prompt: str) -> list:
        return self.agent_cmd + ["--json", "-q", "--warn-denials", "--shallow",
                                 "--confined", "--role-file", self._role(role),
                                 "--toolset", toolset, "--permission-mode", "dontAsk",
                                 "--plan", "off", "--advisor", "off", "--rescue", "off",
                                 "--timeout", str(timeout), "-t", grants,
                                 "--settings-extra", self.settings_path,
                                 "-C", str(cwd), "-f", prompt]

    @staticmethod
    def _resumed(argv: list, resume: str | None) -> list:
        """--resume rides at the very END of the argv, after whatever the role adds
        (the judge's -D): the order is the same shape for a first turn and a resumed
        one, only the pair appended. A falsy sid means a fresh session: no flag."""
        if resume:
            argv += ["--resume", resume]
        return argv

    def coder_argv(self, part, clone: str, prompt: str, resume: str | None) -> list:
        """The coder: its part's owned paths and qwen-test, and nothing else it may
        edit or run. The Bash grant is exactly `Bash(qwen-test:*)` -- the pinned
        runner is the only command a child types."""
        grants = fences.owned_grants(str(clone), part.owns) + ",Bash(qwen-test:*)"
        return self._resumed(self._confined_argv("coder", "Read,Edit,Write,Glob,Grep,Bash",
                                                 grants, self.turn_timeout, clone, prompt),
                             resume)

    def judge_argv(self, part, clone: str, cand_dir: str, prompt: str,
                   resume: str | None) -> list:
        """The judge: no Bash (it runs nothing -- the harness admits its candidates),
        and the ONE Edit rule is its candidate directory; -D lets its read tools
        reach there from the clone it works in, and --resume still comes last."""
        grants = "Read,Glob,Grep,Edit(%s/**)" % fences.rule_path(cand_dir)
        argv = self._confined_argv("judge", "Read,Edit,Write,Glob,Grep", grants,
                                   self.judge_timeout, clone, prompt)
        argv += ["-D", str(cand_dir)]
        return self._resumed(argv, resume)

    def debugger_argv(self, part, clone: str, cand_dir: "str | None", prompt: str,
                      k: int) -> list:
        """One debugger turn of an episode (spec 5.4), always a fresh session: no
        --resume. k=1 is the judge's shape (Edit only on its candidate dir, -D to
        read it); k=2 has no candidate dir and only the read trio."""
        if k == 1 and cand_dir:
            grants = "Read,Glob,Grep,Edit(%s/**)" % fences.rule_path(cand_dir)
            argv = self._confined_argv("debugger", "Read,Edit,Write,Glob,Grep", grants,
                                       self.judge_timeout, clone, prompt)
            return argv + ["-D", str(cand_dir)]
        return self._confined_argv("debugger", fences.READ_TOOLS, fences.READ_TOOLS,
                                   self.judge_timeout, clone, prompt)

    def auditor_argv(self, part, clone: str, prompt: str, resume: str | None) -> list:
        """The auditor: read-only over the part's clone, no Bash and no Edit -- the
        read trio is both its toolset and its only grants, under the run's deny block."""
        return self._resumed(self._confined_argv("auditor", fences.READ_TOOLS,
                                                 fences.READ_TOOLS, self.turn_timeout,
                                                 clone, prompt), resume)

    def planner_argv(self, repo: str, prompt: str) -> list:
        """The planner: read-only over the repository, so it needs no --confined
        block, no grants and no settings file -- only the read trio and the repo."""
        return self.agent_cmd + ["--json", "-q", "--warn-denials", "--shallow",
                                 "--role-file", self._role("planner"),
                                 "--toolset", fences.READ_TOOLS,
                                 "--permission-mode", "dontAsk",
                                 "--plan", "off", "--advisor", "off", "--rescue", "off",
                                 "--timeout", str(self.turn_timeout),
                                 "-C", str(repo), "-f", prompt]

    # ------------------------------------------------------------------ env
    def child_env(self, name: str, test_cmd: str, inbox: str | None = None,
                  msg_env: dict | None = None) -> dict:
        """The environment of one child: the parent's, minus every inbox and messaging
        name it might inherit from whoever launched the team (a stray QWEN_INBOX would
        deliver a coder's notes to someone else's run), plus the pins the launcher
        reads before it evals any config file, plus this turn's own inbox and the
        caller's msg_env on top."""
        env = {k: v for k, v in os.environ.items()
               if k not in ("QWEN_INBOX", "QWEN_INBOX_DEFER")
               and not k.startswith("QWEN_MSG_")}
        env["QA_TEAM_CHILD"] = "1"
        env["QA_SUPERVISED"] = "1"
        env["QWEN_DEPTH"] = "shallow"
        env["QA_PIN_TEST_CMD"] = test_cmd
        worktrees = os.path.join(self.root, "tmp")
        env["QA_PIN_TEST_WORKTREES"] = worktrees
        env["QWEN_TEST_WORKTREES"] = worktrees
        if inbox:
            env["QWEN_INBOX"] = inbox
        if msg_env:
            env.update(msg_env)
        return env

    # ------------------------------------------------------- launch and stop
    def run(self, name: str, argv: list, env: dict) -> Turn:
        """One turn: the child in its own session (its own process group, so
        stop_all reaches every grandchild), its pipes read to the end, its stdout
        parsed. A child that starts after stop_all was called is killed outright --
        nobody is left to escalate a SIGTERM in that race, and the caller gets the
        rc -1 Turn the stop path always gets."""
        posix = os.name == "posix"
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                             env=env,
                             **({"start_new_session": True} if posix else {}))
        with self._lock:
            self._live.add(p)
            stopping = self._stopping.is_set()
        if stopping:
            _kill_group(p)
            with self._lock:
                self._live.discard(p)
            with contextlib.suppress(Exception):
                p.communicate()
            return Turn(-1, "", "", 0, 0, 0, [], False)
        try:
            out, _err = p.communicate()
        finally:
            with self._lock:
                self._live.discard(p)
        return parse_turn(p.returncode, out or "")

    def stop_all(self) -> None:
        """SIGTERM every live child's group, wait STOP_GRACE seconds in total for
        them (WINDOWS_STOP_GRACE on Windows, where no SIGTERM exists), SIGKILL
        what is left -- then the group once more, POSIX: a grandchild
        that outlived its leader must not survive the stop either."""
        self._stopping.set()
        with self._lock:
            live = list(self._live)
        # Windows has no SIGTERM to send (_term_group is a no-op there): a child that
        # got the console's Ctrl-C is already winding down and needs only moments; one
        # stopped by the run itself (budget, wall time) would never end on its own.
        grace = STOP_GRACE if os.name == "posix" else WINDOWS_STOP_GRACE
        deadline = time.time() + grace
        try:
            for p in live:
                _term_group(p)
            for p in live:
                try:
                    p.wait(timeout=max(0.0, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    _kill_group(p)      # the whole group, not just the leader
        except KeyboardInterrupt:
            # A second Ctrl-C must not skip the kill.
            for p in live:
                _kill_group(p)
            raise
        if os.name == "posix":
            for p in live:
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)


class Sessions:
    """Session ids keyed by (role, part_id): a coder and a judge of the same part each
    keep their own, and one never resumes into the other's context. resume_id answers
    before a turn -- fresh ("first"), reuse switched off ("reuse off"), the session's
    context past the ceiling ("ceiling"), or the last resume having failed ("resume
    failed") -- and fresh_reason says which of those the last answer was. A turn that
    timed out carries no session: record keeps the previous id for it, so a retry
    resumes where the work was, not at zero."""

    def __init__(self, reuse: bool, ceiling: int, context_of=None):
        self.reuse = bool(reuse)
        self.ceiling = ceiling
        self._context_of = context_of if context_of is not None else self._ctx_default
        self._sids = {}
        self._failed = set()
        self._reasons = {}

    @staticmethod
    def _ctx_default(cwd, sid):
        return ctx_from_transcript(os.path.join(transcript_dir(str(cwd)), sid + ".jsonl"))

    def resume_id(self, role: str, part_id: str, cwd: str) -> "str | None":
        key = (role, part_id)
        sid = self._sids.get(key)
        if not sid:
            self._reasons[key] = "resume failed" if key in self._failed else "first"
            return None
        if not self.reuse:
            self._reasons[key] = "reuse off"
            return None
        ctx = self._context_of(cwd, sid)
        if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx >= self.ceiling:
            self._reasons[key] = "ceiling"
            return None
        self._reasons[key] = None
        return sid

    def record(self, role: str, part_id: str, turn) -> None:
        """The turn's session id, when it has one. An empty one (a timeout, or a
        record that never named a session) changes nothing: the id before it stays."""
        sid = getattr(turn, "session", "") or ""
        if sid:
            key = (role, part_id)
            self._sids[key] = sid
            self._failed.discard(key)

    def mark_failed(self, role: str, part_id: str) -> None:
        """The recorded id no longer answers a resume: drop it and say so, once --
        the next resume_id is fresh work, not another attempt at the dead session."""
        key = (role, part_id)
        self._sids.pop(key, None)
        self._failed.add(key)
        self._reasons[key] = "resume failed"

    def fresh_reason(self, role: str, part_id: str) -> "str | None":
        """The reason of the last resume_id for this (role, part): the name of why
        the answer was None, or None when the last answer WAS a session id."""
        return self._reasons.get((role, part_id))
