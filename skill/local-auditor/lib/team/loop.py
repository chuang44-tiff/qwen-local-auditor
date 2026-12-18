"""The build team's per-part round loop and its scheduler.

One shared clone per part (plus the plan's setup run), coder turns in parallel under
a seat limit with one seat kept free for the judge, and the stops that end a run:
ready, a round cap, no progress, a token budget, a soft wall time or an interrupt.
The main thread is the only one that decides; worker threads run one job each and
post the result to a queue. A coder job is a coder turn followed by the part's
checks in place; a judge job diagnoses the failing checks and admits the judge's
failing tests. Ownership is enforced after every coder turn, a failing part gets its
judge, a judge test that never passes after admission is dropped as disputed, and a
two-strike on a failing check raises an escalation.

Merging, publishing and the report are not here: every part's commit stays "" until
the merge step fills it. After every processed result the run writes <root>/state.json
atomically, so an outside watcher can read where the team stands.

Paths under the run root: .no-hooks (the git passed in pins its hooksPath there),
clones/<pid>, parts/<pid> (prompts, turn json, the judge's reply and store),
judge-cand/<pid>-<n> (one judge turn's candidate tests -- OUTSIDE parts/, whose deny
rules would refuse the judge's every Write), tmp (alternate indexes and junit
reports), agents/<name> (an agent's inbox and msg dir, when the run has a relay),
activity/<name>.jsonl (the page's per-agent hook files) and state.json.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from lib import checks, taskfile, testrun
from lib.team import (agents, audit, finish, gitops, judge, plan, prompts, rescue, roles,
                      sync)


REOPEN_CAP = 2      # the one default of Knobs.reopen_cap (requests + syncs share it)


@dataclass
class Knobs:
    max_rounds: int = 8
    repair_cap: int = 3
    budget_tokens: int = 0        # 0 = off; compared with input+output tokens of all calls
    wall_time: int = 8 * 3600     # seconds; 0 = off
    seats: int = 5                # 2..5; seats-1 coder slots, 1 judge slot
    judge_timeout: int = 1200
    judge_candidates: int = 3
    turn_timeout: int = 0
    reuse: bool = True
    context_ceiling: int = 128000
    check_timeout: int = 600      # per check and per judge admission run
    roles: bool = False           # --roles: the role team (opt-in)
    audit_cap: int = 2            # auditor rejections per part per reopen epoch; 0 = no auditor
    stuck_after: int = 2          # consecutive checked rounds failing the same check id
    debug_episodes: int = 2       # total debugger episodes per part
    budget_seconds: int = 0       # 0 = off; hard time stop for the run
    rescue: str = ""              # --rescue MODEL: the cloud rescue model; "" = rescue off
    rescue_cap: int = 0           # run-wide rescue cap, at most 1 per part; 0 = unlimited
    reopen_cap: int = REOPEN_CAP  # reopens of a part's readiness per run


def needs_setup(paths) -> bool:
    """True when any path is a dependency manifest or a lockfile (spec 5.8a)."""
    return any(plan.is_manifest(p) or p.rsplit("/", 1)[-1] in plan.LOCKFILES
               for p in paths)


@dataclass
class PartState:
    id: str
    clone: str
    base: str                     # clone HEAD sha at creation
    round: int = 0                # coder rounds completed (checked turns)
    ready: bool = False
    stopped: str = ""             # "" or the part's stop reason
    failing: frozenset = frozenset()   # failing check ids after the last round
    diagnoses: list = field(default_factory=list)   # judge diagnosis texts, oldest first
    strikes: dict = field(default_factory=dict)     # check id -> diagnoses seen while failing
    disputed: dict = field(default_factory=dict)    # judge check id -> round it was dropped
    requests: list = field(default_factory=list)    # held (from_part, path, change, why)
    commit: str = ""              # filled by the merge step later; always "" here
    last_tree: str = ""           # after-tree of the last round (post-restore)
    last_output: str = ""         # failing checks' evidence + detail, for judge and hand-off
    findings: list = field(default_factory=list)    # ownership findings of the last turn
    continue_reason: str = ""     # non-empty when the last coder turn was empty or timed out
    admitted_round: dict = field(default_factory=dict)  # judge check id -> round admitted
    pending_from: set = field(default_factory=set)  # owners whose files await hand-over
    waiting_on: set = field(default_factory=set)    # reopened owners: parks this part
    reopens: int = 0              # times this part's readiness was reopened this run
    handed: list = field(default_factory=list)      # (owner_id, paths) the prompt must carry
    # role team (--roles) state; inert without it
    state: str = "open"           # roles.STATES; ready == (state == "green")
    busy: str = ""                # "" or one of roles.BUSY: at most one job per part
    audit_findings: list = field(default_factory=list)   # auditor findings, never st.findings
    audit_rejections: int = 0     # auditor rejections in this reopen epoch
    stuck_streak: int = 0         # consecutive checked rounds the same check failed
    stuck: bool = False           # update_stuck said so; a debug episode is due
    d2_pending: bool = False      # an open debug episode still owes its second debugger
    episodes: int = 0             # debug episodes used
    pending_syncs: list = field(default_factory=list)    # peer greens awaiting application
    green_commit: str = ""        # the immutable green commit (refs/qla/green/<pid>)
    green_owned_tree: str = ""    # its owned-paths tree
    last_pushed: str = ""         # the owned tree last pushed to peers (the dedupe key)
    sync_notes: list = field(default_factory=list)   # (from_part, paths) a sync reopen carries
    setup_failed: str = ""        # roles: the last Setup re-run's output while it fails
    sync_failure: str = ""        # the failing output of the re-check that reopened it
    rescued: bool = False         # the rescue was used
    rescue_due: bool = False      # rescue decided; its thread starts once the judge is done
    check_summary: str = ""       # the last checked round's passing checks, for the auditor
    debug: list = field(default_factory=list)   # (angle, diagnosis, requests) for the next coder prompt
    syncs_in: int = 0             # peer pushes applied to this part (changed files only)
    syncs_out: int = 0            # this part's greens applied by peers
    sync_reopens: int = 0         # reopens caused by a failing sync re-check

    def __setattr__(self, name, value):
        # roles: every state change lands in state_history (adjacent repeats once), so
        # the report can show how a part got where it is without each caller logging
        object.__setattr__(self, name, value)
        if name == "state":
            hist = self.__dict__.setdefault("state_history", [])
            if not hist or hist[-1] != value:
                hist.append(value)


RECHECK_CAP = 2     # sync re-checks of green parts that may run at once


def _noop_event(kind, **fields):
    return None


def _is_judge_id(pid, cid):
    """True when cid is the part's judge check id "<pid>.j<n>"."""
    prefix = "%s.j" % pid
    return cid.startswith(prefix) and cid[len(prefix):].isdigit()


def _safe_prompt(text):
    """Keep a prompt writable: git reads file names with surrogateescape, so a
    finding's path can carry lone surrogates, and the prompt files are written as
    strict UTF-8. Bytes that cannot encode go in as the replacement character;
    text that encodes is returned untouched. The turn's json keeps the faithful
    (escaped) name."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return text


class Run:
    """The team's round loop over one plan: clones, schedules, enforces and stops."""

    def __init__(self, plan, root: str, repo: str, knobs: Knobs, launcher, git,
                 events=None, sessions=None, clock=time.monotonic, relay=None):
        self.plan = plan
        self.root = str(root)
        self.repo = str(repo)
        self.knobs = knobs
        self.launcher = launcher
        self.git = git
        self._events = events if events is not None else _noop_event
        self.sessions = (sessions if sessions is not None
                         else agents.Sessions(knobs.reuse, knobs.context_ceiling))
        self.clock = clock
        self.relay = relay
        self.parts = {}
        self.tokens = 0
        self.cache_read = 0
        self.stop_reason = ""
        self.escalations = []
        self.dropped = []
        self.requests_log = []
        self.fresh_starts = []
        self.judge_runs = []
        self.handovers = []
        self.audits = []                  # roles: one dict per auditor job (verdict etc.)
        self.accepted_over_audit = []     # roles: findings a part went green over
        self.debug_runs = []              # roles: one dict per finished debug episode
        self._recheck_live = set()        # roles: green parts running a sync re-check
        self._recheck_n = {}
        self._unchecked = set()           # roles: coder turns that returned after a run stop
        self._claude_procs = rescue.ProcList()   # roles: the live rescue Claude process
        self._rescue_used = 0             # roles: rescues decided this run (run-wide cap)
        self.rescue_runs = []             # roles: one dict per finished rescue
        self._debug_live = 0              # roles: debugger turns running (each holds a seat)
        self._episodes = {}               # roles: pid -> the open episode's state
        self._judge_skipped = set()       # parked parts whose requesting judge round is owed
        self._lock = threading.Lock()
        self._handover_gate = threading.Lock()   # held while copying: a reopen waits, so
        #                                         # a hand-over never races its live owner
        self._results = queue.Queue()
        self._live = 0
        self._coder_live = set()
        self._auditor_live = set()
        self._audit_n = {}
        self._judge_busy = False
        self._judge_pending = deque()
        self._judge_wait = set()
        self._coder_n = {}
        self._judge_n = {}
        self._prev_failing = {}
        self._prev_tree = {}
        self._window_pending = set()
        self._window_ready = set()
        self._window_before = {}
        self._started = 0.0

    # ------------------------------------------------------------------- paths
    @property
    def _tmp(self):
        return os.path.join(self.root, "tmp")

    def _clone_dir(self, pid):
        return os.path.join(self.root, "clones", pid)

    def _part_dir(self, pid):
        return os.path.join(self.root, "parts", pid)

    def _part(self, pid):
        return next(p for p in self.plan.parts if p.id == pid)

    def _event(self, kind, **fields):
        self._events(kind, **fields)

    def _env_for(self, name):
        """The child env of one turn. With a relay the agent gets its own inbox
        (deferred, so notes wait between turns for the next prompt's drain), its
        msg env for the reply/ask_main tools, and its own activity file, which
        the watch page folds as the agent's row."""
        if self.relay is None:
            return self.launcher.child_env(name, self.plan.test_cmd)
        msg_env = self.relay.add_agent(name)
        env = self.launcher.child_env(name, self.plan.test_cmd,
                                      inbox=self.relay.inbox(name), msg_env=msg_env)
        activity = os.path.join(self.root, "activity")
        os.makedirs(activity, exist_ok=True)
        env["QWEN_INBOX_DEFER"] = "1"
        env["QWEN_WATCH_ACTIVITY"] = os.path.join(activity, "%s.jsonl" % name)
        return env

    def _drain_notes(self, name: str) -> str:
        """The agent's queued notes as prompt text, taken out of its inbox (""
        without a relay, or when the inbox holds nothing). This is the drain: call
        it once per turn, since a second call finds the inbox empty."""
        if self.relay is None:
            return ""
        return self.relay.drain(name) or ""

    def _with_notes(self, name, text):
        """A prompt with the agent's drained notes appended after the rest of it
        (untouched without a relay, or when its inbox holds nothing)."""
        drained = self._drain_notes(name)
        return text + drained if drained else text

    # -------------------------------------------------------------------- stop
    def _set_stop(self, reason):
        with self._lock:
            first = not self.stop_reason
            if first:
                self.stop_reason = reason
        if first:
            self._event("stop", reason=reason)

    @staticmethod
    def _run_wide(reason):
        """True for a stop that ends the whole run even in roles mode (spec 5.2):
        a token budget, budget seconds, wall time or an interrupt."""
        return reason.startswith(("budget", "wall time", "interrupted"))

    def _stop_part(self, pid, reason):
        st = self.parts[pid]
        st.stopped = reason
        if self.knobs.roles:
            st.state = "stopped"
        self._window_pending.discard(pid)
        if not self.knobs.roles or self._run_wide(reason):
            self._set_stop(reason)
        # a stopped owner never becomes ready again: its waiters are unparked and
        # their owed hand-over abandoned. This stop stops the whole run too, and a
        # judge can never lead to another coder turn once _dispatch is silent --
        # so no owed judge is queued here.
        waiters = []
        for other in self.parts.values():
            if other.id == pid:
                continue
            was_waiting = pid in other.waiting_on
            if was_waiting or pid in other.pending_from:
                other.waiting_on.discard(pid)
                other.pending_from.discard(pid)
                # only a part that was parked (not one that merely owed a copy) is
                # "unparked" here: its wait is what ended
                if was_waiting and not other.waiting_on:
                    waiters.append(other.id)
        if waiters:
            self._event("handover_abandoned", parts=waiters)

    def _queue_owed_judge(self, pid):
        """Queue the judge job the part's requesting round skipped, as _after_coder
        would have queued it: same evidence, same judge wait. Queued, never started
        from here: _dispatch fills the seat while the run still dispatches -- the
        only unpark that queues is the build loop's live-run deadlock unpark."""
        if pid in self._judge_skipped:
            self._judge_skipped.discard(pid)
            st = self.parts[pid]
            if st.ready or st.stopped or pid in self._judge_wait:
                return
            self._judge_pending.append((pid, st.last_output))
            self._judge_wait.add(pid)

    def interrupt(self):
        """Stop the run: callable from another thread or a signal handler. In-flight
        jobs still return (launcher.stop_all ends them) and their results are
        recorded; nothing new starts."""
        self.stop_reason = "interrupted"
        self._event("stop", reason="interrupted")
        self._claude_procs.close()
        self.launcher.stop_all()

    def _budget_expire(self):
        """The hard time stop: record it, end the live rescue Claude and every live
        child (the same path an interrupt takes). Their results still come back."""
        self._set_stop("budget seconds")
        self._claude_procs.close()
        self.launcher.stop_all()

    def _next_result(self):
        """The next job result. With --budget-seconds the wait is bounded by the time
        left; at expiry the run stops hard and the outstanding results are drained
        (the stop ends their children, so they return)."""
        limit = self.knobs.budget_seconds
        while limit and not self.stop_reason:
            remaining = limit - (self.clock() - self._started)
            if remaining <= 0:
                self._budget_expire()
                break
            try:
                return self._results.get(timeout=max(0.1, remaining))
            except queue.Empty:
                continue
        # A timed poll, not a bare get(): on Windows a lock wait with no timeout can
        # keep Ctrl-C from reaching this (the main) thread until a result arrives.
        while True:
            try:
                return self._results.get(timeout=0.5)
            except queue.Empty:
                continue

    # ------------------------------------------------------------------- build
    def build(self):
        """Clone every part, run the setup, then schedule coder and judge jobs until
        every part is ready or stopped, or a run stop happens. Returns the stop
        reason, or "ready" when all parts came there."""
        os.makedirs(os.path.join(self.root, ".no-hooks"), exist_ok=True)
        os.makedirs(self._tmp, exist_ok=True)
        for part in self.plan.parts:
            pid = part.id
            dest = self._clone_dir(pid)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            base = gitops.make_clone(self.git, self.repo, dest)
            self.parts[pid] = PartState(pid, dest, base)
            self._event("clone", part=pid, base=base)
            if self.plan.setup:
                rc, _out = testrun._run(testrun.split_command(self.plan.setup), dest,
                                        self.knobs.check_timeout, "setup")
                self._event("setup", part=pid, rc=rc)
                if rc != 0:
                    return "setup failed %s" % pid
        self._started = self.clock()
        self._start_window()
        while True:
            self._dispatch()
            if self._live <= 0:
                parked = [q for q, s in self.parts.items() if s.waiting_on]
                if parked:
                    # nothing can run and the waiters wait on parts that never come
                    # back (each other, say): unpark them and let the run decide.
                    # A live run queues their owed judges; a stopped run starts no
                    # judge for them -- no coder turn could follow it -- and ends.
                    for q in parked:
                        self.parts[q].waiting_on = set()
                        if not self.stop_reason:
                            self._queue_owed_judge(q)
                    self._event("handover_abandoned", parts=parked)
                    if not self.stop_reason:
                        continue
                break
            kind, pid, payload, exc = self._next_result()
            self._live -= 1
            if kind == "coder":
                self._after_coder(pid, payload, exc)
            elif kind == "auditor":
                self._after_auditor(pid, payload, exc)
            elif kind == "recheck":
                self._after_recheck(pid, payload, exc)
            elif kind == "debug":
                self._after_debug_turn(pid, payload, exc)
            elif kind == "debugdone":
                self._after_debug_episode(pid, payload, exc)
            elif kind == "rescue":
                self._after_rescue(pid, payload, exc)
            else:
                self._after_judge(pid, payload, exc)
        if self.parts and all(st.ready for st in self.parts.values()):
            return "ready"
        if self.knobs.roles and self.stop_reason != "interrupted":
            # a part that stopped on an error is a harness error for the whole run
            # (exit 8) even though the other parts were left to finish
            for pid, st in self.parts.items():
                if (st.stopped or "").startswith("error"):
                    return st.stopped
        if (self.knobs.roles and not self.stop_reason and self.parts
                and all(st.ready or st.stopped for st in self.parts.values())):
            return "parts stopped"       # part-local stops only: nothing ended the run
        return self.stop_reason

    # -------------------------------------------------------------- scheduling
    def _may_dispatch(self):
        if self.stop_reason:
            return False
        if self.knobs.budget_tokens and self.tokens >= self.knobs.budget_tokens:
            self._set_stop("budget")
            return False
        return True

    def _dispatch(self):
        """Fill the reserved judge seat first (FIFO, one job at a time), then coder
        jobs up to seats-1. A part waiting on its judge gets no coder slot."""
        self._dispatch_rescues()
        while not self.stop_reason and not self._judge_busy and self._judge_pending:
            pid, out = self._judge_pending[0]
            if not self._may_dispatch():
                return
            self._judge_pending.popleft()
            self._start_judge(pid, out)
        coder_slots = self.knobs.seats - 1
        if self.knobs.roles:
            # debugger turns and auditors share the coder seats; they rank before a
            # coder (spec 5.7): an open episode's second debugger, new episodes, then
            # auditors. A debugger turn takes one seat, so an episode whose second
            # turn finds none waits for one; nothing preempts it.
            started = True
            while started and not self.stop_reason:
                started = False
                for kind, pid in roles.next_job(self.parts, self.plan,
                                                len(self.parts), 0):
                    if kind not in ("debugger2", "debugger", "auditor"):
                        continue
                    if kind == "debugger" and (pid in self._judge_wait
                                               or self.parts[pid].waiting_on):
                        continue             # the part's judge job goes first
                    if self._seats_used() >= coder_slots:
                        break
                    if not self._may_dispatch():
                        return
                    if kind == "auditor":
                        self._start_auditor(pid)
                    elif kind == "debugger":
                        self._start_episode(pid)
                    else:
                        self._start_debug_turn(pid, 2)
                    started = True
                    break                    # the job list is stale: ask again
        while (not self.stop_reason and self._seats_used() < coder_slots):
            pid = self._next_coder_pid()
            if pid is None:
                break
            if not self._may_dispatch():
                return
            self._start_coder(pid)
        # sync re-checks of green parts have their own allowance, outside the seats
        while self.knobs.roles and not self.stop_reason \
                and len(self._recheck_live) < RECHECK_CAP:
            due = [pid for kind, pid in roles.next_job(
                self.parts, self.plan, 0, RECHECK_CAP - len(self._recheck_live))
                if kind == "recheck"]
            if not due:
                break
            if not self._may_dispatch():
                return
            self._start_recheck(due[0])

    def _dispatch_rescues(self):
        """Start the rescue of every part that is due one and whose judge job is over.
        A rescue takes no seat (it is a cloud call). On a stopped run a due part is just
        released: no call is made."""
        for pid, st in self.parts.items():
            if not st.rescue_due or pid in self._judge_wait:
                continue
            if self.stop_reason:
                st.rescue_due, st.busy = False, ""
                continue
            st.rescue_due = False
            self._start_rescue(pid)

    def _seats_used(self):
        """Seats taken: coder, auditor and debugger turns (spec 5.7)."""
        return len(self._coder_live) + len(self._auditor_live) + self._debug_live

    def _next_coder_pid(self):
        if self.knobs.roles:
            # least-advanced part first: (round, plan index), via the pure scheduler.
            # A stuck part is due a debugger episode, never a coder turn.
            for kind, pid in roles.next_job(self.parts, self.plan, len(self.parts), 0):
                if (kind == "coder" and pid not in self._coder_live
                        and pid not in self._judge_wait):
                    return pid
            return None
        for part in self.plan.parts:
            pid = part.id
            st = self.parts[pid]
            # a parked requester (waiting_on non-empty) gets no coder job: it waits
            # for the owner's hand-over, and its judge round is owed, not dropped
            if (st.ready or st.stopped or st.waiting_on
                    or pid in self._coder_live or pid in self._judge_wait):
                continue
            return pid
        return None

    def _start_coder(self, pid):
        def work():
            turn, exc = None, None
            try:
                turn = self.coder_turn(pid)
                if self.knobs.roles and self.stop_reason:
                    # the run already stopped (budget expiry): no checks, no Setup
                    self._unchecked.add(pid)
                else:
                    self.check_part(pid)
            except Exception as caught:      # a failed job is recorded, never fatal
                exc = caught
            self._results.put(("coder", pid, turn, exc))
        self._coder_live.add(pid)
        if self.knobs.roles:
            self.parts[pid].busy = "coding"
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-coder" % pid).start()

    def _start_recheck(self, pid):
        """A sync re-check of a green part: it takes the part's busy flag, applies the
        queued pushes, and re-runs the part's checks without counting a round."""
        def work():
            applied, exc = [], None
            try:
                applied = self.run_recheck(pid)
            except Exception as caught:      # a failed job is recorded, never fatal
                exc = caught
            self._results.put(("recheck", pid, applied, exc))
        self._recheck_live.add(pid)
        self.parts[pid].busy = "sync-rechecking"
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-recheck" % pid).start()

    def _start_auditor(self, pid):
        def work():
            result, exc = ("skipped", []), None
            try:
                result = self.run_auditor(pid)
            except Exception as caught:      # a failed audit is skipped, never fatal
                exc = caught
            self._results.put(("auditor", pid, result, exc))
        self._auditor_live.add(pid)
        self.parts[pid].busy = "auditing"
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-auditor" % pid).start()

    def _start_episode(self, pid):
        """Open a debug episode: the part is busy "debugging" until admission is over.
        Debugger 1 starts now; debugger 2 starts when a seat is free (it outranks
        every other job). Both write under parts/<pid>/judge/<n>-d<k>/."""
        st = self.parts[pid]
        with self._lock:
            self._judge_n[pid] = self._judge_n.get(pid, 0) + 1
            n = self._judge_n[pid]
        self._episodes[pid] = {"n": n, "res": {}, "started": set(), "running": 0,
                               "round": st.round}
        st.busy = "debugging"
        st.d2_pending = True
        self._start_debug_turn(pid, 1)

    def _start_debug_turn(self, pid, k):
        ep = self._episodes[pid]
        st = self.parts[pid]
        if k == 2:
            st.d2_pending = False

        def work():
            res, exc = None, None
            try:
                res = self.run_debugger(pid, ep["n"], k)
            except Exception as caught:      # a failed turn is an empty diagnosis
                exc = caught
            self._results.put(("debug", pid, (k, res), exc))
        ep["started"].add(k)
        ep["running"] += 1
        self._debug_live += 1
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-debug-%d" % (pid, k)).start()

    def _after_debug_turn(self, pid, payload, exc):
        k, res = payload
        ep = self._episodes[pid]
        st = self.parts[pid]
        self._debug_live -= 1
        ep["running"] -= 1
        ep["res"][k] = res if exc is None and res else ("", [])
        if len(ep["res"]) == 2 and not self.stop_reason:
            self._start_admission(pid)
        elif ep["running"] == 0 and len(ep["started"]) < 2 and self.stop_reason:
            # a run stop: the second debugger never gets a seat, so nothing remains
            # to admit; the part is released as it was (no episode was used)
            st.busy = ""
            st.d2_pending = False
            del self._episodes[pid]
        elif len(ep["res"]) == 2:
            st.busy = ""                     # stopped run: no admission
            del self._episodes[pid]
        self._write_state()

    def _start_admission(self, pid):
        """Both debugger turns are in: d1's candidates are admitted in a worker thread
        (never the main one) with the part still busy."""
        ep = self._episodes[pid]

        def work():
            out, exc = None, None
            try:
                out = self.admit_episode(pid, ep)
            except Exception as caught:
                exc = caught
            self._results.put(("debugdone", pid, out, exc))
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-debug-admit" % pid).start()

    def _after_debug_episode(self, pid, out, exc):
        st = self.parts[pid]
        st.busy = ""
        st.d2_pending = False
        self._episodes.pop(pid, None)
        if exc is not None:
            self._stop_part(pid, "error %s" % pid)
            self._write_state()
            return
        st.debug = out["debug"]
        st.episodes += 1
        st.stuck = False
        st.stuck_streak = 0
        self._write_state()

    def _rescue_allowed(self, st):
        k = self.knobs
        return bool(k.rescue) and not st.rescued and (
            k.rescue_cap == 0 or self._rescue_used < k.rescue_cap)

    def _start_rescue(self, pid):
        """The part's one Claude call, off the main thread; the part stays busy
        "rescuing" and no seat is held."""
        def work():
            res, exc = ("guidance", ""), None
            try:
                res = rescue.call(self, pid)
            except Exception as caught:      # a failed call is no guidance, never fatal
                exc = caught
            self._results.put(("rescue", pid, res, exc))
        self._event("rescue_start", part=pid)
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-rescue" % pid).start()

    def _after_rescue(self, pid, res, exc):
        st = self.parts[pid]
        st.busy = ""
        kind, text = ("guidance", "") if exc is not None else res
        with self._lock:
            self.rescue_runs.append({"part": pid, "kind": kind, "text": text})
        self._event("rescue", part=pid, answer=kind)
        if self.stop_reason:
            pass                             # interrupted: nothing more to decide
        elif kind == "recut":
            # the reason lands in state.json: one line, cut at 200 characters
            self._stop_part(pid, "re-cut needed: %s" % finish.one_line(text)[:200])
        elif text:
            st.debug = list(st.debug) + [("rescue", text, [])]
            st.stuck = False
            st.stuck_streak = 0
        else:
            self._stop_part(pid, "debug episodes %s" % pid)
        self._write_state()

    def _start_judge(self, pid, failing_output):
        def work():
            diagnosis, exc = "", None
            try:
                diagnosis = self.run_judge(pid, failing_output)
            except Exception as caught:
                exc = caught
            self._results.put(("judge", pid, diagnosis, exc))
        self._judge_busy = True
        self._live += 1
        threading.Thread(target=work, daemon=True, name="%s-judge" % pid).start()

    # ------------------------------------------------------- result processing
    def _after_coder(self, pid, turn, exc):
        self._coder_live.discard(pid)
        st = self.parts[pid]
        st.busy = ""
        if exc is not None:
            self._stop_part(pid, "error %s" % pid)
            self._write_state()
            return
        if pid in self._unchecked:
            # returned after the run stopped, never checked: nothing to judge it by
            self._unchecked.discard(pid)
            self._write_state()
            return
        rnd = st.round
        prev = self._prev_failing.get(pid, frozenset())
        if self.knobs.roles:
            # the round after a debug episode says whether it fixed the stuck checks
            with self._lock:
                for ep in self.debug_runs:
                    if ep["part"] == pid and ep.get("fixed", True) is None:
                        ep["fixed"] = not (st.failing & set(ep.get("failing", ())))
        self._drop_disputed(pid, st, rnd, prev)
        self._route_requests(pid, turn)
        if not st.failing and not st.ready and not st.stopped:
            if self.knobs.roles and self.knobs.audit_cap > 0:
                # passing checks: the auditor decides next, and the part is not ready
                # (nobody takes its files) until it is green
                st.state = "green-pending-audit"
                self._window_pending.discard(pid)
                self._window_ready.add(pid)
            else:
                self._go_green(pid, rnd)
        # a judge test admitted after the previous round was not active then: its
        # arrival is not a change the coder failed to make, so it is left out of the
        # comparison
        compared = frozenset(cid for cid in st.failing
                             if st.admitted_round.get(cid) != rnd - 1)
        # a requester whose files are owed by an owner that is still open (neither
        # ready nor stopped) is waiting on that owner's work, not stalling on its
        # own: the no-progress stop skips it. The round cap does not.
        awaiting_open_owner = any(not self.parts[o].ready and not self.parts[o].stopped
                                  for o in st.pending_from)
        passing = st.ready or st.state == "green-pending-audit"
        if (not passing and not st.stopped and not st.waiting_on
                and not awaiting_open_owner and rnd >= 2
                and compared == prev and st.last_tree == self._prev_tree.get(pid, "")):
            self._stop_part(pid, "no progress %s" % pid)
        if (not passing and not st.stopped and not st.waiting_on
                and rnd >= self.knobs.max_rounds):
            self._stop_part(pid, "round cap %s" % pid)
        if self.knobs.roles and not passing and not st.stopped:
            # a check blocked on an open owner this part sent a REQUEST to waits
            # like awaiting_open_owner; it does not count toward stuck
            if roles.update_stuck(st, st.failing, prev, awaiting_open_owner,
                                  self.knobs.stuck_after):
                if st.episodes < self.knobs.debug_episodes:
                    st.stuck = True          # a debug episode is due (dispatched later)
                elif self._rescue_allowed(st):
                    st.rescued = True        # one Claude call per part, run-wide capped
                    self._rescue_used += 1
                    st.rescue_due = True     # starts once the part's judge job is done
                    st.busy = "rescuing"
                else:
                    self._stop_part(pid, "debug episodes %s" % pid)
        if not passing and not st.stopped and st.failing:
            if self.knobs.roles and rnd <= 1:
                pass                         # no judge on the first failure
            elif st.waiting_on:
                # the round that requested parks its coder: the judge job is owed,
                # queued when the wait ends -- which is only the build loop's
                # live-run handover_abandoned unpark; _stop_part queues nothing,
                # and its stop abandons the owed round with the run
                self._judge_skipped.add(pid)
            else:
                self._judge_pending.append((pid, st.last_output))
                self._judge_wait.add(pid)
        self._prev_failing[pid] = st.failing
        self._prev_tree[pid] = st.last_tree
        self._window_pending.discard(pid)
        self._end_window_if_done()
        self._write_state()

    def _go_green(self, pid, rnd):
        """The part is ready: the one place readiness is set (roles: state green)."""
        st = self.parts[pid]
        st.ready = True
        if self.knobs.roles:
            st.state = "green"
        self._window_pending.discard(pid)
        self._window_ready.add(pid)
        if self.knobs.roles:
            try:
                self._push_green(pid)
            except Exception:
                # a git failure pinning the green commit stops this part, not the run
                st.ready = False
                self._window_ready.discard(pid)
                self._stop_part(pid, "error %s" % pid)
                return
        self._event("ready", part=pid, round=rnd)
        # an owner that came back ready releases its parked requesters: their
        # next coder turn takes the hand-over (round counters unchanged)
        for other in self.parts.values():
            other.waiting_on.discard(pid)
            if self.knobs.roles:
                other.pending_from.discard(pid)      # the push queued above owes it

    def _push_green(self, pid):
        """Spec 5.5: pin the part's green commit, then queue its owned tree for every
        other live part -- unless the owned files are what the last push already
        carried. One entry per source: a newer push replaces an unapplied older one."""
        st = self.parts[pid]
        commit, owned = sync.green_commit(self.git, st.clone, st.base, self.plan, pid,
                                          os.path.join(self._tmp, "idx-%s-green" % pid))
        st.green_commit, st.green_owned_tree = commit, owned
        if owned == st.last_pushed:
            return
        st.last_pushed = owned
        with self._lock:
            for other in self.parts.values():
                if other.id != pid and not other.stopped:
                    other.pending_syncs = [s for s in other.pending_syncs
                                           if s[0] != pid] + [(pid, owned)]
        self._event("push", part=pid, tree=owned)

    def _maybe_setup(self, pid, paths):
        """Re-run the plan's Setup in the part's clone when a path just written there is
        a dependency manifest or lockfile (spec 5.8a). A failing Setup is recorded on
        the part and reads as the failing check id "setup" in check_part -- never an
        abort. A lockfile the Setup wrote that the part does not own is put back."""
        st = self.parts[pid]
        # a failed Setup is retried at every opportunity: its cause is often not a
        # manifest (a module the coder writes next, a timeout, a peer's synced manifest)
        if not self.plan.setup or not (needs_setup(paths) or st.setup_failed):
            return
        idx = os.path.join(self._tmp, "idx-%s-setup" % pid)
        try:
            before = gitops.tree_of(self.git, st.clone, idx + "-pre")
            rc, out = testrun._run(testrun.split_command(self.plan.setup), st.clone,
                                   self.knobs.check_timeout, "setup")
            after = gitops.tree_of(self.git, st.clone, idx + "-post")
            if before != after:
                entries = gitops._tree_entries(self.git, st.clone, before)
                names = self.git.run(st.clone, "-c", "core.quotePath=false", "diff-tree",
                                     "-r", "--name-only", "--no-renames", "-z", before,
                                     after).split("\0")
                for path in names:
                    if (path and path.rsplit("/", 1)[-1] in plan.LOCKFILES
                            and plan.owner_of(self.plan, path) != pid):
                        gitops._restore(self.git, st.clone, entries, path)
        except Exception as exc:        # a Setup problem must never take the run down
            rc, out = 1, "setup error: %s: %s" % (type(exc).__name__, exc)
        self._event("setup", part=pid, rc=rc, rerun=True,
                    error=str(out).strip()[:300] if rc != 0 else "")
        st.setup_failed = "" if rc == 0 else (
            str(out).strip() or "setup failed (exit %s)" % (rc,))

    def run_recheck(self, pid: str) -> list:
        """The sync re-check job: apply the queued pushes, run Setup if needed, then the
        part's checks without counting a round. Returns what was applied."""
        st = self.parts[pid]
        applied = sync.apply(self, pid)
        self._maybe_setup(pid, [p for _frm, ps in applied for p in ps])
        if not applied and not st.setup_failed:
            return applied               # nothing landed: the green checks still stand
        with self._lock:
            self._recheck_n[pid] = self._recheck_n.get(pid, 0) + 1
            n = self._recheck_n[pid]
        idx = os.path.join(self._tmp, "idx-%s-recheck-%d" % (pid, n))
        whole = gitops.tree_of(self.git, st.clone, idx + "-whole")
        owned = sync.owned_tree(self.git, st.clone, self.plan, pid, idx + "-owned")
        failing, _results, _out = self.check_part(pid, count_round=False)
        path = os.path.join(self._part_dir(pid), "recheck-%d.json" % n)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"role": "recheck", "failing": sorted(failing), "tree": whole,
                       "owned_tree": owned,
                       "synced": {frm: list(ps) for frm, ps in applied}}, fh)
        self._event("recheck", part=pid, failing=sorted(failing))
        return applied

    def _after_recheck(self, pid, applied, exc):
        """A green part's re-check is over. Passing: it stays green. Failing: it reopens
        while reopen_cap lasts (the one cap requests share), else it stops -- never
        left green on files its peers just broke."""
        self._recheck_live.discard(pid)
        st = self.parts[pid]
        st.busy = ""
        if exc is not None:
            self._stop_part(pid, "error %s" % pid)
        elif st.stopped or not st.failing:
            pass
        elif st.state != "green":
            # a REQUEST reopened the part while the re-check ran: it is already open
            # and counted. The notes and the failing output ride its next coder turn;
            # nothing is counted and it is never stopped here.
            st.sync_notes = st.sync_notes + list(applied)
            st.sync_failure = st.last_output
        elif st.reopens < self.knobs.reopen_cap:
            st.reopens += 1
            st.sync_reopens += 1
            with self._handover_gate:
                st.ready = False
                st.state = "open"
                st.audit_rejections = 0
            st.audit_findings = []
            st.sync_notes = list(applied)
            st.sync_failure = st.last_output
            self._window_ready.discard(pid)
            if self._window_pending:
                self._window_pending.add(pid)
            self._event("reopen", part=pid, by="sync")
        else:
            st.ready = False
            self._window_ready.discard(pid)
            self._stop_part(pid, "reopen cap %s" % pid)
        self._write_state()

    def _after_auditor(self, pid, result, exc):
        """The auditor's verdict (spec 5.3, 5.4). findings: back to open for a coder
        turn while rejections last, else green over the audit (recorded). signoff or
        skipped (a timeout, an error, a malformed reply): green -- unless a REQUEST is
        held for this part, which reopens it instead, as a reopen."""
        self._auditor_live.discard(pid)
        st = self.parts[pid]
        st.busy = ""
        verdict, findings = result if exc is None else ("skipped", [])
        rnd = st.round
        if st.stopped:
            self._write_state()
            return
        with self._lock:
            held = bool(st.requests)
            if held and st.reopens >= self.knobs.reopen_cap:
                # the cap is spent: a held request gets the direct-request cap
                # disposition -- refused, no reopen
                for fp, path, change, why in st.requests:
                    for entry in self.requests_log:
                        if (entry["from_part"], entry["to_part"], entry["path"],
                                entry["change"], entry["why"]) == (fp, pid, path, change,
                                                                   why) \
                                and entry["disposition"] == "delivered to an open owner":
                            entry["disposition"] = "owner was ready; reopen cap reached"
                            break
                st.requests = []
                held = False
        if verdict == "findings" and st.audit_rejections < self.knobs.audit_cap:
            st.audit_findings = list(findings)
            if held:
                # findings AND a peer's REQUEST: a reopen -- it counts toward the
                # cap and starts a new audit epoch; the findings still go to the coder
                st.reopens += 1
                st.audit_rejections = 0
            else:
                st.audit_rejections += 1
            st.state = "open"
            self._window_ready.discard(pid)
            self.audits.append({"part": pid, "round": rnd, "verdict": "findings",
                                "findings": list(findings)})
            self._event("audit", part=pid, verdict="findings", n=len(findings))
        else:
            over = verdict == "findings"
            self.audits.append({"part": pid, "round": rnd, "verdict": verdict,
                                "findings": list(findings), "accepted_over": over})
            self._event("audit", part=pid, verdict=verdict, n=len(findings))
            if held:
                # a peer asked this part for a change while it was being audited:
                # the audit does not outrank it; the epoch (and its cap) starts anew
                st.reopens += 1
                st.state = "open"
                st.audit_rejections = 0
                st.audit_findings = []
                self._window_ready.discard(pid)
            else:
                if over:
                    self.accepted_over_audit.append({"part": pid, "round": rnd,
                                                     "findings": list(findings)})
                    st.audit_findings = []
                self._go_green(pid, rnd)
        self._write_state()

    def _drop_disputed(self, pid, st, rnd, prev):
        """A judge id that failed both this round and the previous one, where both
        rounds came after its admission round, is dropped as disputed."""
        if not prev:
            return
        store = None
        for cid in sorted(st.failing):
            if cid not in prev or not _is_judge_id(pid, cid):
                continue
            admitted = st.admitted_round.get(cid)
            if admitted is None or not (rnd > admitted and rnd - 1 > admitted):
                continue
            if store is None:
                store = judge.JudgeStore(self._part_dir(pid), pid)
            store.drop(cid, "disputed")
            st.failing = frozenset(x for x in st.failing if x != cid)
            st.disputed[cid] = rnd
            self.dropped.append({"part": pid, "check_id": cid, "round": rnd,
                                 "output": st.last_output})
            if cid in self._window_before.get(pid, frozenset()):
                self._window_before[pid] = frozenset(
                    x for x in self._window_before[pid] if x != cid)

    def _route_requests(self, pid, turn):
        """A coder's REQUEST lines go to the owner of the named path; held requests
        wait there until the owner's next coder prompt carries them. A request whose
        own round just failed reopens an owner that was already ready (up to
        reopen_cap times, shared with sync reopens) and parks the requester: its coder turn, once the owner is
        ready again, takes the owner's files over by hand-over. A request to an open
        owner only registers the owner in pending_from -- the requester keeps running."""
        st = self.parts[pid]
        for path, change, why in prompts.parse_requests(turn.result):
            owner = plan.owner_of(self.plan, path)
            if owner is None or owner == pid:
                disposition, to = "no owner", owner or ""
            elif self.parts[owner].stopped:
                disposition, to = "owner stopped", owner
            elif self.parts[owner].ready:
                if st.failing and self.parts[owner].reopens < self.knobs.reopen_cap:
                    ost = self.parts[owner]
                    # the gate makes the reopen wait for any hand-over that is
                    # copying this owner right now: that copy sees the owner's
                    # complete ready state, never a torn working tree
                    with self._handover_gate:
                        ost.ready = False
                        if self.knobs.roles:
                            ost.state = "open"
                            ost.audit_rejections = 0
                    with self._lock:
                        ost.requests.append((pid, path, change, why))
                    self._window_ready.discard(owner)
                    if self._window_pending:
                        self._window_pending.add(owner)
                    ost.reopens += 1
                    st.pending_from.add(owner)
                    st.waiting_on.add(owner)
                    disposition, to = "reopened a ready owner", owner
                    self._event("reopen", part=owner, by=pid)
                elif st.failing:
                    disposition, to = "owner was ready; reopen cap reached", owner
                else:
                    disposition, to = "owner was ready; requester passed", owner
            else:
                with self._lock:
                    self.parts[owner].requests.append((pid, path, change, why))
                st.pending_from.add(owner)
                disposition, to = "delivered to an open owner", owner
            self.requests_log.append({"from_part": pid, "to_part": to, "path": path,
                                      "change": change, "why": why,
                                      "disposition": disposition})

    def _after_judge(self, pid, diagnosis, exc):
        self._judge_busy = False
        self._judge_wait.discard(pid)
        st = self.parts[pid]
        if exc is not None:
            self._stop_part(pid, "error %s" % pid)
            self._write_state()
            return
        if diagnosis:
            st.diagnoses.append(diagnosis)
        for cid in sorted(st.failing):
            st.strikes[cid] = st.strikes.get(cid, 0) + 1
            if st.strikes[cid] == 2:
                self.escalations.append({"part": pid, "check_id": cid,
                                         "diagnoses": list(st.diagnoses)})
        # the part is open again for its next coder job
        self._write_state()

    # ------------------------------------------------------------ round windows
    def _start_window(self):
        self._window_pending = {pid for pid, st in self.parts.items()
                                if not st.ready and not st.stopped}
        self._window_ready = set()
        self._window_before = {pid: self.parts[pid].failing
                               for pid in self._window_pending}

    def _end_window_if_done(self):
        if self._window_pending:
            return
        after = {pid: st.failing for pid, st in self.parts.items()
                 if not st.ready and not st.stopped}
        if (self.knobs.wall_time
                and self.clock() - self._started > self.knobs.wall_time
                and not self.healthy(self._window_before, after, self._window_ready)):
            self._set_stop("wall time")
        self._start_window()

    def healthy(self, before: dict, after: dict, became_ready: set) -> bool:
        """Did the window make progress: something became ready, or some part's
        failing set shrank -- discounting judge ids that only appeared during the
        window (a new judge test is not a regression). Pure."""
        if became_ready:
            return True
        for pid, failing in (after or {}).items():
            have = set((before or {}).get(pid, ()))
            kept = set(failing) - {c for c in failing
                                   if _is_judge_id(pid, c) and c not in have}
            if kept < have:
                return True
        return False

    # -------------------------------------------------------------- state file
    def _roles_state(self, pid, st):
        """The role team's per-part fields of state.json (spec 5.9): nothing the models
        wrote beyond counts and fixed words (a re-cut stop's one-line reason, cut at 200
        characters, is the one exception). A skipped audit is its own verdict."""
        with self._lock:
            audits = [a for a in self.audits if a["part"] == pid]
            rescue = [r["kind"] if r["text"] or r["kind"] == "recut" else "no guidance"
                      for r in self.rescue_runs if r["part"] == pid]
            accepted = sum(1 for a in self.accepted_over_audit if a["part"] == pid)
        return {"state": st.state, "busy": st.busy,
                "state_history": list(st.__dict__.get("state_history", [])),
                "green_commit": st.green_commit,
                "audits": [{"round": a["round"],
                            "verdict": ("audit-skipped" if a["verdict"] == "skipped"
                                        else a["verdict"]),
                            "n_findings": len(a.get("findings", []))} for a in audits],
                "audit_rejections": st.audit_rejections,
                "accepted_over_audit": accepted,
                "episodes": st.episodes, "reopens": st.reopens,
                "syncs_in": st.syncs_in, "syncs_out": st.syncs_out,
                "sync_reopens": st.sync_reopens,
                "setup_failed": bool(st.setup_failed),
                "rescued": st.rescued, "rescue": rescue[-1] if rescue else ""}

    def _write_state(self):
        data = {"stop": self.stop_reason, "tokens": self.tokens,
                "cache_read": self.cache_read,
                "parts": {pid: {"round": st.round, "ready": st.ready,
                                "stopped": st.stopped, "failing": sorted(st.failing),
                                "disputed": dict(st.disputed), "commit": st.commit}
                          for pid, st in self.parts.items()}}
        if self.knobs.roles:
            for pid, st in self.parts.items():
                data["parts"][pid].update(self._roles_state(pid, st))
            with self._lock:
                data["audits"] = len(self.audits)
                data["accepted_over_audit"] = len(self.accepted_over_audit)
                data["debug_runs"] = len(self.debug_runs)
                data["rescues"] = len(self.rescue_runs)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix="state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, os.path.join(self.root, "state.json"))
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    # ------------------------------------------------------------- coder turns
    def _drain(self, st):
        """The part's held requests and handed-over entries, taken out atomically
        under the run lock -- _route_requests (the main thread) appends while this
        worker reads, so the swap needs the lock and nothing else does: no I/O,
        no agent call, runs under it. The lists stand empty until the next route
        (or the put-back of an aborted prompt)."""
        with self._lock:
            held = list(st.requests)
            st.requests = []
            handed = list(st.handed)
            st.handed = []
        return held, handed

    def coder_turn(self, pid: str, merged_stat: str = ""):
        """One coder turn: the prompt (first, fresh with a handoff, or a resumed
        continue), the launch with ownership enforced after it, and the turn's json.
        A failed resume is retried once as a fresh start; the turn's notes are
        drained once and ride both prompts."""
        st = self.parts[pid]
        part = self._part(pid)
        clone = st.clone
        n = self._coder_n[pid] = self._coder_n.get(pid, 0) + 1
        # the hand-over runs at the very start of the turn, before _launch_coder takes
        # the before tree: the copied files are already in the clone when the turn
        # starts, so the ownership check never flags them, and a copy that is owed but
        # whose owner is not ready yet simply stays in pending_from for a later turn.
        # A ready owner is never live -- and a reopen waits on the gate below, so the
        # owner's coder cannot start while this copy reads its working tree.
        with self._handover_gate:
            # roles mode: the green commit's sync is the only delivery (spec 5.5), so
            # the live-tree hand-over never runs
            for owner in ([] if self.knobs.roles else sorted(st.pending_from)):
                ost = self.parts[owner]
                if not ost.ready:
                    continue
                paths = gitops.hand_over(self.git, ost.clone, clone, self.plan, owner,
                                         os.path.join(self._tmp,
                                                      "idx-%s-%d-hand-%s" % (pid, n, owner)))
                st.pending_from.discard(owner)
                if paths:
                    st.handed.append((owner, paths))
                    self._event("handover", part=pid, owner=owner, files=len(paths))
                    self.handovers.append({"owner": owner, "to": pid,
                                           "round": ost.round, "paths": paths})
        syncs, last_failure = [], ""
        if self.knobs.roles:
            # push-on-green (spec 5.5): queued peer greens land BEFORE the before-tree is
            # taken, so the copied files never read as this turn's edits. A sync reopen
            # already applied its pushes; its note and failing output ride this prompt.
            syncs = list(st.sync_notes)
            last_failure = st.sync_failure
            st.sync_notes, st.sync_failure = [], ""
            if not last_failure and st.failing:
                # the checks that failed last round, with their output: a Setup
                # failure rides along as the check id "setup"
                last_failure = "%s\n%s" % (", ".join(sorted(st.failing)),
                                           st.last_output)
            applied = sync.apply(self, pid)
            syncs += applied
            self._maybe_setup(pid, [p for _frm, ps in applied for p in ps])
        self._judge_skipped.discard(pid)
        # the auditor's findings ride this turn's prompt (fresh or resumed) once
        audit_findings = list(st.audit_findings)
        st.audit_findings = []
        debug = list(st.debug)               # the episode's diagnoses ride this turn once
        st.debug = []
        this_round = st.round + 1
        last_diagnosis = st.diagnoses[-1] if st.diagnoses else ""

        def fresh_text():
            # drains what it carries: held requests and hand-overs ride every fresh
            # prompt (the hand-off and the retry after a failed resume alike)
            held, handed = self._drain(st)
            handoff = prompts.handoff_text(self.plan, part, self._diff_stat(st),
                                           st.last_output, last_diagnosis)
            return prompts.coder_prompt(self.plan, part, first=True,
                                        merged_stat=merged_stat, handoff=handoff,
                                        requests=held, handed=handed,
                                        audit_findings=audit_findings, debug=debug,
                                        syncs=syncs, last_failure=last_failure,
                                        roles_rule=self.knobs.roles)

        sid = None
        if n == 1:
            held, handed = self._drain(st)
            text = prompts.coder_prompt(self.plan, part, first=True,
                                        merged_stat=merged_stat, requests=held,
                                        handed=handed, audit_findings=audit_findings,
                                        debug=debug, syncs=syncs,
                                        last_failure=last_failure,
                                        roles_rule=self.knobs.roles)
        else:
            sid = self.sessions.resume_id("coder", pid, clone)
            if sid is None:
                text = fresh_text()
                self._record_fresh(pid, this_round,
                                   self.sessions.fresh_reason("coder", pid))
            else:
                held, handed = self._drain(st)
                text = prompts.coder_prompt(self.plan, part, first=False,
                                            diagnosis=last_diagnosis,
                                            findings=list(st.findings),
                                            requests=held, merged_stat=merged_stat,
                                            handed=handed,
                                            audit_findings=audit_findings,
                                            debug=debug, syncs=syncs,
                                            last_failure=last_failure,
                                            roles_rule=self.knobs.roles)
            if st.continue_reason:
                text = prompts.continue_prompt(st.continue_reason) + "\n" + text
        # drained once for the turn: a failed resume must not empty the inbox for
        # the retry, whose prompt therefore carries the same notes
        notes_text = self._drain_notes("%s-coder" % pid)
        text = text + notes_text if notes_text else text
        prompt_path = prompts.write_prompt(self._part_dir(pid), n, _safe_prompt(text))
        before, head_before, turn = self._launch_coder(pid, part, clone, prompt_path,
                                                       sid, n)
        if sid and turn.rc in (2, 8):
            self.sessions.mark_failed("coder", pid)
            # what the aborted prompt was to carry goes back under the lock: the
            # requests were never carried (the hand-over text likewise; the copy
            # itself is never undone)
            with self._lock:
                if held:
                    st.requests = held + st.requests
                if handed:
                    st.handed = handed + st.handed
            text = fresh_text()
            text = text + notes_text if notes_text else text
            prompt_path = prompts.write_prompt(self._part_dir(pid), n,
                                               _safe_prompt(text))
            self._record_fresh(pid, this_round, "resume failed")
            before, head_before, turn = self._launch_coder(pid, part, clone,
                                                           prompt_path, None, n)
        with self._lock:
            self.tokens += turn.tokens_in + turn.tokens_out
            self.cache_read += turn.cache_read
        self.sessions.record("coder", pid, turn)
        if turn.timed_out:
            st.continue_reason = "timed out"
        elif not turn.result.strip():
            st.continue_reason = "empty result"
        else:
            st.continue_reason = ""
        after = gitops.tree_of(self.git, clone,
                               os.path.join(self._tmp, "idx-%s-%d-post" % (pid, n)))
        st.findings = gitops.enforce_ownership(self.git, clone, part, self.plan,
                                               before, after, st.base, head_before,
                                               manifest_exempt=self.knobs.roles)
        if st.findings:
            st.last_tree = gitops.tree_of(
                self.git, clone,
                os.path.join(self._tmp, "idx-%s-%d-restored" % (pid, n)))
        else:
            st.last_tree = after
        whole = st.last_tree
        if self.knobs.roles:
            # Setup re-runs after enforcement, before the checks (spec 5.8a); the tree
            # the coder left is the one the stuck/no-progress logic compares
            changed = self.git.run(
                clone, "-c", "core.quotePath=false", "diff-tree", "-r", "--name-only",
                "--no-renames", "-z", before, whole).split("\0")
            if not self.stop_reason:
                self._maybe_setup(pid, [c for c in changed if c])
            # no-progress compares the part's own files only: synced peer files
            # must not mask a coder that did nothing (spec 5.2)
            st.last_tree = sync.owned_tree(
                self.git, clone, self.plan, pid,
                os.path.join(self._tmp, "idx-%s-%d-owned" % (pid, n)))
        self._write_turn_json(pid, n, this_round, turn, whole)
        self._event("turn", part=pid, role="coder", round=this_round, rc=turn.rc)
        return turn

    def _launch_coder(self, pid, part, clone, prompt_path, sid, n):
        before = gitops.tree_of(self.git, clone,
                                os.path.join(self._tmp, "idx-%s-%d-pre" % (pid, n)))
        head_before = self.git.run(clone, "rev-parse", "HEAD")
        self._event("turn_start", part=pid, role="coder",
                    round=self.parts[pid].round + 1)
        turn = self.launcher.run(
            "%s-coder" % pid,
            self.launcher.coder_argv(part, clone, prompt_path, sid),
            self._env_for("%s-coder" % pid))
        return before, head_before, turn

    def _record_fresh(self, pid, rnd, reason):
        with self._lock:
            self.fresh_starts.append({"part": pid, "role": "coder", "round": rnd,
                                      "reason": reason})

    def _diff_stat(self, st):
        return self.git.run(st.clone, "diff", "--stat", st.base)

    def _write_turn_json(self, pid, n, rnd, turn, whole=""):
        st = self.parts[pid]
        data = {"role": "coder", "round": rnd, "rc": turn.rc, "session": turn.session,
                "tokens_in": turn.tokens_in, "tokens_out": turn.tokens_out,
                "cache_read": turn.cache_read, "denied": list(turn.denied),
                "timed_out": bool(turn.timed_out),
                "findings": [[f.kind, f.path] for f in st.findings]}
        if self.knobs.roles:
            # the trees the round's checks ran on (spec 5.5): the part's own slice and
            # the whole clone
            data["owned_tree"], data["tree"] = st.last_tree, whole
        path = os.path.join(self._part_dir(pid), "turn-%d.json" % n)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    # ------------------------------------------------------------------ checks
    def check_part(self, pid: str, count_round: bool = True) -> tuple:
        """The part's checks run IN PLACE in its clone: its plan checks, then one
        test item per active judge file. The plan-wide checklist is the merge
        step's job, never run here. count_round=False (a sync re-check) leaves
        st.round alone."""
        st = self.parts[pid]
        part = self._part(pid)
        store = judge.JudgeStore(self._part_dir(pid), pid)
        store.restore_into(st.clone)
        items, ids = [], {}
        for i, c in enumerate(part.checks):
            idx = i + 1
            items.append(taskfile.Item(idx, c.text, c.kind, c.arg))
            ids[idx] = c.id
        for cid, stored in store.active():
            idx = len(items) + 1
            items.append(taskfile.Item(idx, "judge test %s" % cid, "test",
                                       "%s/%s/%s" % (judge.JUDGE_ROOT, pid,
                                                     os.path.basename(stored))))
            ids[idx] = cid
        results = checks.run_checks(items, st.clone, test_cmd=self.plan.test_cmd,
                                    timeout=self.knobs.check_timeout,
                                    worktree=st.clone)
        failing = frozenset(ids[r.index] for r in results if r.status != "PASS")
        chunks = ["%s: %s\n%s" % (ids[r.index], r.evidence, r.detail)
                  for r in results if r.status != "PASS"]
        if self.knobs.roles and st.setup_failed:
            failing = failing | {"setup"}
            chunks.insert(0, "setup: the plan's Setup failed after a manifest "
                             "change\n%s" % st.setup_failed)
        if count_round:
            st.round += 1
        st.check_summary = "\n".join("%s: PASS %s" % (ids[r.index], r.evidence)
                                     for r in results if r.status == "PASS")
        st.failing = failing
        st.last_output = "\n\n".join(chunks)
        self._event("checks", part=pid, round=st.round, failing=sorted(failing))
        return failing, results, st.last_output

    # ----------------------------------------------------------------- auditor
    def run_auditor(self, pid: str) -> tuple:
        """One read-only auditor turn on the part's clone: (verdict, findings). The
        part's busy flag keeps every other job off the clone, so the diff (owned paths
        only, new files included, size-capped) and the files the auditor reads are the
        tree the checks passed on. The scratch index owned_diff uses is per clone: one
        job per part keeps it safe. A timeout is a skipped audit. The turn's full
        reply is saved scrubbed beside its prompt (never raw thinking)."""
        st = self.parts[pid]
        part = self._part(pid)
        with self._lock:
            self._audit_n[pid] = self._audit_n.get(pid, 0) + 1
            n = self._audit_n[pid]
        adir = os.path.join(self._part_dir(pid), "audit", str(n))
        os.makedirs(adir, exist_ok=True)
        diff = sync.owned_diff(self.git, st.clone, st.base, st.last_tree, self.plan, pid)
        names = [cid for cid, _stored in
                 judge.JudgeStore(self._part_dir(pid), pid).active()]
        text = self._with_notes("%s-auditor" % pid, audit.prompt(
            self.plan, part, diff, st.check_summary, names))
        prompt_path = os.path.join(adir, "prompt.md")
        with open(prompt_path, "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(text))
        sid = self.sessions.resume_id("auditor", pid, st.clone)
        self._event("turn_start", part=pid, role="auditor", round=st.round)
        turn = self.launcher.run(
            "%s-auditor" % pid,
            self.launcher.auditor_argv(part, st.clone, prompt_path, sid),
            self._env_for("%s-auditor" % pid))
        if sid and turn.rc in (2, 8):
            # a dead session: retire it and retry once fresh, as the coder path does
            self.sessions.mark_failed("auditor", pid)
            with self._lock:
                self.tokens += turn.tokens_in + turn.tokens_out
                self.cache_read += turn.cache_read
            turn = self.launcher.run(
                "%s-auditor" % pid,
                self.launcher.auditor_argv(part, st.clone, prompt_path, None),
                self._env_for("%s-auditor" % pid))
        with self._lock:
            self.tokens += turn.tokens_in + turn.tokens_out
            self.cache_read += turn.cache_read
        self.sessions.record("auditor", pid, turn)
        with open(os.path.join(adir, "reply.md"), "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(finish.scrub(turn.result)) + "\n")
        self._event("turn", part=pid, role="auditor", round=st.round, rc=turn.rc)
        if turn.timed_out or turn.rc != 0:
            return "skipped", []
        return audit.parse(turn.result)

    # ------------------------------------------------------------------- judge
    def _cand_dir(self, pid, n):
        """One judge turn's candidate directory: <root>/judge-cand/<pid>-<n>/, deliberately
        OUTSIDE parts/ -- the run's deny block seals parts/** (agents/** and asks/**
        with it) against every team child, and a deny beats the judge's own grant, so a
        candidate dir under parts/ could never be written to."""
        return os.path.join(self.root, "judge-cand", "%s-%s" % (pid, n))

    def run_judge(self, pid: str, failing_output: str) -> str:
        """One judge turn for the part and the admission gate: the judge writes its
        failing candidates under the candidate directory it is given (outside parts/,
        see _cand_dir), only those that fail first are admitted into the store. The
        turn's full reply goes to the judge dir as reply.md, scrubbed of any thinking
        span -- the report's judge line points the reader there. A call that times out,
        errors or admits nothing is not retried. Returns the diagnosis."""
        st = self.parts[pid]
        part = self._part(pid)
        with self._lock:
            self._judge_n[pid] = self._judge_n.get(pid, 0) + 1
            n = self._judge_n[pid]
        jdir = os.path.join(self._part_dir(pid), "judge", str(n))
        cand_dir = self._cand_dir(pid, n)
        cand_rel = os.path.join(cand_dir, "tests", "judge", pid) + os.sep
        os.makedirs(cand_rel, exist_ok=True)
        sid = self.sessions.resume_id("judge", pid, st.clone)
        os.makedirs(jdir, exist_ok=True)
        prompt_path = os.path.join(jdir, "prompt.md")
        # the fate of the part's earlier judge tests, from its store: active ones by
        # id, dropped ones as disputed (the store keeps the ids, not the reasons)
        prior = judge.JudgeStore(self._part_dir(pid), pid)
        judge_tests = ([{"check_id": cid, "state": "active", "why": ""}
                        for cid, _stored in prior.active()]
                       + [{"check_id": cid, "state": "dropped", "why": ""}
                          for cid in prior.disputed()])
        jtext = self._with_notes("%s-judge" % pid, prompts.judge_prompt(
            self.plan, part, failing_output, list(st.diagnoses), cand_rel,
            judge_tests=judge_tests))
        with open(prompt_path, "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(jtext))
        self._event("turn_start", part=pid, role="judge", round=st.round)
        turn = self.launcher.run(
            "%s-judge" % pid,
            self.launcher.judge_argv(part, st.clone, cand_dir, prompt_path, sid),
            self._env_for("%s-judge" % pid))
        with self._lock:
            self.tokens += turn.tokens_in + turn.tokens_out
            self.cache_read += turn.cache_read
        self.sessions.record("judge", pid, turn)
        # the whole reply, thinking spans out (the report's own scrub), beside the
        # prompt it answers: the one-line judge entry in the report points here. The
        # prompt's own rule keeps it writable -- a --json record can carry an escaped
        # lone surrogate (\udcff, the bytes git reads with surrogateescape), which the
        # strict UTF-8 file cannot hold; a reply file must never cost the part its turn.
        with open(os.path.join(jdir, "reply.md"), "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(finish.scrub(turn.result)) + "\n")
        diagnosis = ""
        if not turn.timed_out:
            try:
                diagnosis = prompts.parse_diagnosis(turn.result)
                if self.knobs.roles:         # no raw thinking is ever stored (spec 5.4)
                    diagnosis = rescue.clean(diagnosis)
            except Exception:
                diagnosis = ""
        self._cap_candidates(cand_rel)
        store = judge.JudgeStore(self._part_dir(pid), pid)
        admissions = judge.admit(store, st.clone, cand_dir, self.plan.test_cmd,
                                 self.knobs.check_timeout, self._tmp)
        for a in admissions:
            if a.admitted:
                st.admitted_round[a.check_id] = st.round
        with self._lock:
            self.judge_runs.append({"part": pid, "n": n, "diagnosis": diagnosis,
                                    "admissions": admissions})
        self._event("judge", part=pid, n=n, rc=turn.rc,
                    admitted=sum(1 for a in admissions if a.admitted))
        return diagnosis

    def run_debugger(self, pid: str, n: int, k: int):
        """One debugger turn of episode n, fresh session (never --resume). Returns
        (scrubbed diagnosis, suggested request lines). d1 may write candidate tests under
        judge-cand/<pid>-<n>-d1 (admitted later, by the episode's worker); d2 has no
        candidate dir and returns a diagnosis, plus any REQUEST lines it suggests."""
        st = self.parts[pid]
        part = self._part(pid)
        name = "%s-debug-%d" % (pid, k)
        ddir = os.path.join(self._part_dir(pid), "judge", "%d-d%d" % (n, k))
        os.makedirs(ddir, exist_ok=True)
        cand_dir = cand_rel = None
        judge_tests = None
        if k == 1:
            cand_dir = self._cand_dir(pid, "%d-d1" % n)
            cand_rel = os.path.join(cand_dir, "tests", "judge", pid) + os.sep
            os.makedirs(cand_rel, exist_ok=True)
            prior = judge.JudgeStore(self._part_dir(pid), pid)
            judge_tests = ([{"check_id": cid, "state": "active", "why": ""}
                            for cid, _stored in prior.active()]
                           + [{"check_id": cid, "state": "dropped", "why": ""}
                              for cid in prior.disputed()])
        text = self._with_notes(name, prompts.debugger_prompt(
            self.plan, part, st.last_output, list(st.diagnoses), cand_rel, k,
            judge_tests=judge_tests))
        prompt_path = os.path.join(ddir, "prompt.md")
        with open(prompt_path, "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(text))
        self._event("turn_start", part=pid, role="debug-%d" % k, round=st.round)
        turn = self.launcher.run(
            name, self.launcher.debugger_argv(part, st.clone, cand_dir, prompt_path, k),
            self._env_for(name))
        with self._lock:
            self.tokens += turn.tokens_in + turn.tokens_out
            self.cache_read += turn.cache_read
        clean = rescue.clean(turn.result)
        with open(os.path.join(ddir, "reply.md"), "w", encoding="utf-8") as fh:
            fh.write(_safe_prompt(clean) + "\n")
        self._event("debug_turn", part=pid, n=n, k=k, rc=turn.rc)
        if turn.timed_out or not clean:
            return "", []
        if k == 1:
            return prompts.parse_diagnosis(clean), []
        asked = ["REQUEST: %s" % " | ".join(r) for r in prompts.parse_requests(clean)]
        body = "\n".join(line for line in clean.splitlines()
                         if not line.strip().startswith("REQUEST:")).strip()
        return body, asked

    def admit_episode(self, pid: str, ep: dict) -> dict:
        """The episode's worker: admit d1's candidates (at most judge_candidates) and
        build what the next coder prompt carries -- (angle, diagnosis, requests) for
        each debugger that said something. Runs off the main thread, part busy."""
        st = self.parts[pid]
        n = ep["n"]
        d1, d2 = ep["res"].get(1, ("", [])), ep["res"].get(2, ("", []))
        cand_dir = self._cand_dir(pid, "%d-d1" % n)
        store = judge.JudgeStore(self._part_dir(pid), pid)
        admissions = judge.admit(store, st.clone, cand_dir, self.plan.test_cmd,
                                 self.knobs.check_timeout, self._tmp,
                                 max_admit=self.knobs.judge_candidates)
        for a in admissions:
            if a.admitted:
                st.admitted_round[a.check_id] = st.round
        debug, diagnoses = [], []
        new_ids = [a.check_id for a in admissions if a.admitted]
        pinned = ("New failing tests now pin this (check ids): %s"
                  % ", ".join(new_ids)) if new_ids else ""
        if d1[0] or pinned:
            debug.append(("the bug is in this part's code",
                          "\n\n".join(x for x in (d1[0], pinned) if x), list(d1[1])))
        if d1[0]:
            diagnoses.append(("the bug is in this part's code", d1[0]))
        if d2[0]:
            debug.append(("the part is right; the cause is elsewhere", d2[0], list(d2[1])))
            diagnoses.append(("the part is right; the cause is elsewhere", d2[0]))
        with self._lock:
            self.debug_runs.append({"part": pid, "n": n, "admissions": admissions,
                                    "diagnoses": diagnoses,
                                    "failing": sorted(st.failing), "fixed": None})
        self._event("debug", part=pid, n=n,
                    admitted=sum(1 for a in admissions if a.admitted))
        return {"debug": debug}

    def _cap_candidates(self, cand_rel):
        """Keep the first N candidate files under the candidate directory (filename
        order); the extras go before admission ever sees them."""
        cap = self.knobs.judge_candidates
        files = []
        for dirpath, dirnames, names in os.walk(cand_rel):
            dirnames.sort()
            for name in names:
                files.append(os.path.join(dirpath, name))
        files.sort(key=lambda p: os.path.relpath(p, cand_rel).replace(os.sep, "/"))
        for path in files[cap:]:
            with contextlib.suppress(OSError):
                os.remove(path)
