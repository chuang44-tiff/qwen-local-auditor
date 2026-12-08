"""The role team's part state machine: the states and busy flags, the pure job
scheduler (spec 5.2, 5.7) and the pure stuck detector. No I/O, no threads: the loop
owns the state and calls these."""
from __future__ import annotations

STATES = ("open", "green-pending-audit", "green", "stopped")
BUSY = ("coding", "checking", "auditing", "debugging", "sync-rechecking", "rescuing")


def update_stuck(st, failing: frozenset, prev: frozenset, blocked_by_open_owner: bool,
                 stuck_after: int) -> bool:
    """Update st.stuck_streak for one checked round and say whether the part is now
    stuck: the same check id failed stuck_after consecutive checked rounds. Call it
    after the round's disputed judge tests were dropped. Green (nothing failing) or a
    failing set that shrank resets the streak; a round blocked on an open owner the
    part sent a REQUEST to does not count (the streak is left as it is)."""
    if not failing:
        st.stuck_streak = 0
        return False
    if blocked_by_open_owner:
        return False
    if prev and failing < prev:               # strictly fewer failures: progress
        st.stuck_streak = 0
        return False
    st.stuck_streak = st.stuck_streak + 1 if failing & prev else 1
    return st.stuck_streak >= stuck_after


def next_job(parts: dict, plan, seats_free: int, rechecks_free: int) -> list:
    """(job_kind, pid) pairs in priority order, at most one job per part:
    1. "debugger2", the second debugger of an open episode (never preempted);
    2. "debugger", a new episode for a stuck open part;
    3. "auditor", a green-pending-audit part;
    4. "coder", open parts ordered by (round, plan index).
    These draw on seats_free. "recheck" (a green part with pending syncs) draws on
    rechecks_free instead. A busy or stopped part gets nothing new."""
    order = {p.id: i for i, p in enumerate(plan.parts)}
    ids = sorted(parts, key=lambda pid: order.get(pid, len(order)))
    used, jobs = set(), []

    def take(kind, pid):
        jobs.append((kind, pid))
        used.add(pid)

    seats = max(seats_free, 0)
    for pid in ids:                           # 1: the open episode's second debugger
        st = parts[pid]
        if seats and st.busy == "debugging" and st.d2_pending and not st.stopped:
            take("debugger2", pid)
            seats -= 1
    free = [pid for pid in ids if pid not in used and not parts[pid].busy
            and not parts[pid].stopped]
    for pid in free:                          # 2: a new episode
        st = parts[pid]
        if seats and st.state == "open" and st.stuck and pid not in used:
            take("debugger", pid)
            seats -= 1
    for pid in free:                          # 3: the auditor
        if seats and parts[pid].state == "green-pending-audit" and pid not in used:
            take("auditor", pid)
            seats -= 1
    coders = sorted((pid for pid in free if pid not in used
                     and parts[pid].state == "open" and not parts[pid].waiting_on),
                    key=lambda pid: (parts[pid].round, order.get(pid, len(order))))
    for pid in coders:                        # 4: coders, least-advanced part first
        if not seats:
            break
        take("coder", pid)
        seats -= 1
    rechecks = max(rechecks_free, 0)
    for pid in free:                          # sync re-checks: their own allowance
        if rechecks and pid not in used and parts[pid].state == "green" \
                and parts[pid].pending_syncs:
            take("recheck", pid)
            rechecks -= 1
    return jobs
