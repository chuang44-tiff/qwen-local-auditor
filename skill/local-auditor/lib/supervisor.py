"""qwen-agent --until-done: keep a local coding session going until the HARNESS says done.

Done is decided here, deterministically: every checklist check is run by this
process after every round. The model cannot tick an item, edit the checklist
(it only ever sees a copy that lives outside the repo), or end the run by
claiming success. A round that leaves work undone resumes the SAME Claude Code
session with a precise "not done" prompt, so the server's prefix cache stays warm.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import (advisor_mcp, asks, checks, decisions, msgdir, notes, probe,  # noqa: E402
                 taskfile, testrun, watch)
from lib.builders import history  # noqa: E402
from lib.swarm_engine import events  # noqa: E402

EXIT_OK, EXIT_USAGE, EXIT_APIERR, EXIT_HARNESS = 0, 2, 4, 8
EXIT_PARTIAL, EXIT_NOPROGRESS, EXIT_DIRTY, EXIT_LOCKED, EXIT_INTERRUPTED = 11, 12, 13, 14, 130
AGENT_USAGE, AGENT_PREFLIGHT, AGENT_APIERR, AGENT_TIMEOUT, AGENT_EMPTY, AGENT_HARNESS = 2, 3, 4, 5, 6, 8

FIRST = """You are working on the task below until every checklist item's check passes.

RULES.
1. The harness, not you, decides when you are done. After you stop it runs every check
   itself. If anything still fails it resumes this session and tells you what.
   {shell}
2. You cannot tick or edit checklist items. If an item is wrong, write a DEVIATION block
   and leave the item.
3. Record every deliberate departure from the spec as a DEVIATION block (format in your
   role instructions). An unrecorded departure keeps the task open.
4. Create no scratch, probe or throwaway files in the repository. If you create one,
   delete it before you stop.
5. End EVERY turn with visible text: files changed, check results, what is next. A turn
   with only thinking is a failed turn.

# The task

{task}

# Decisions recorded so far

{log}
"""

NOT_DONE = """Not done. The harness ran every check after your last reply:

{fails}
{unlogged}
DO THIS NOW.
1. Read the first failing line above. Name its cause in one sentence.
2. Fix that cause. Run the check again.
3. If you changed the spec on purpose, write a DEVIATION block for it.
4. Delete any scratch or probe file you created.
5. End with visible text: what you changed and the check result. Do not end with thinking only."""

# --review-round: one extra round, resumed in the same session, after the checks first pass.
REVIEW_ROUND = """Review round: every check passes. Break your change before it is final.
STEPS.
1. List each thing you changed and each checklist item.
2. For each one, find one input, state or code path that makes it wrong. Look at: empty or
   huge input, paths with spaces, non-UTF-8 bytes, platform differences, an interrupted
   or resumed run.
3. For each case, {check_it}. If it fails, fix it.
4. Delete every scratch or probe file you created in this round. No new files may remain
   unless the task asks for them.
5. Reply in this format: one DEVIATION block per deliberate departure, then the files you
   changed, then one line per case: `n. HOLDS <evidence>` or `n. FIXED <path:line>`.
The harness runs every check again after this round."""

# The round's shell, as FIRST and REVIEW_ROUND state it: qwen-test when a test command is
# configured, none under --test-no-cmd (no `test` check and no QWEN_TEST_CMD).
SHELL_TEST = "- Run tests with `qwen-test [SELECTOR]`; it is your only shell command."
SHELL_NONE = ("- You have no shell: no test command is configured. Use Read, Grep and Glob "
              "for files; the harness runs every check itself after you stop.")
CHECK_TEST = "check it with a test (`qwen-test [SELECTOR]`) or by reading the code again"
CHECK_NONE = "check it by reading the code again"


def state_root():
    explicit = os.environ.get("QWEN_AGENT_STATE")
    if explicit:
        return explicit
    xdg = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(xdg, "qwen-agent", "runs")


def repo_state_dir(repo):
    # realpath, not abspath: a checkout reached through a symlink must share the
    # state dir (and so the lock) of the same checkout reached directly.
    return os.path.join(state_root(), hashlib.sha1(os.path.realpath(repo).encode()).hexdigest()[:8])


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          encoding="utf-8", errors="replace").stdout


def _write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _tree_sig(repo):
    """A hash of the working tree's state: tracked changes plus untracked file contents."""
    h = hashlib.sha1(_git(repo, "diff", "HEAD").encode("utf-8", "replace"))
    for rel in _new_files(repo):
        h.update(rel.encode())
        try:
            with open(os.path.join(repo, rel), "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    return h.hexdigest()


def _backoff():
    raw = os.environ.get("QWEN_SUPERVISOR_BACKOFF", "30,60,120")
    vals = [int(x) for x in raw.split(",") if x.strip()]
    if any(v < 0 for v in vals):
        raise ValueError("negative backoff")
    return vals


def call_agent(agent, repo, prompt_path, session, passthrough, role="coder", test=True,
               probe_here=False, test_cmd=True, advisor=None, plan=None, plan_round=None,
               timeout_extra=0, activity=None, inbox=None, defer=False, msg_env=None):
    # --shallow goes on the command line, not only into the environment below:
    # qwen-agent reads its config file AFTER the environment, so a QWEN_DEPTH=deep
    # sitting in the config would otherwise re-imply depth (a review round, a
    # probe) into every round and into the audit. A typed flag beats env and
    # config alike. The rounds carry the depth the loop decomposed once as typed
    # tokens in the passthrough; nothing else may add to that.
    argv = list(agent) + ["--shallow", "--json", "--warn-denials", "-q", "-r", role]
    if test:
        # No test command (the checklist has no `test` check and QWEN_TEST_CMD is unset):
        # the same fence without qwen-test, since --test refuses to start without one.
        argv.append("--test" if test_cmd else "--test-no-cmd")
    if probe_here:
        argv.append("--probe-here")     # repo is the run's probe sandbox: a whole shell there
    argv += ["-C", repo, "-f", prompt_path]
    if session:
        argv += ["--resume", session]
    argv += list(passthrough)
    if advisor:
        # (model, state dir). Typed AFTER the passthrough on purpose: the advisor is the
        # loop's own arrangement -- one state dir, so ONE QWEN_ADVISOR_MAX_CALLS budget
        # for every round of the run -- and the deviation audit is called without it, so
        # the read-only audit never gets a cloud call of its own.
        argv += ["--advisor", advisor[0], "--advisor-state", advisor[1]]
    if plan:
        # (model, plan dir). Same arrangement as the advisor's: one dir for the whole run, so
        # the ONE plan call is spent once however many rounds there are, and the audit is
        # called without it.
        argv += ["--plan", plan[0], "--plan-state", plan[1]]
    if timeout_extra:
        # The round may sit in the plan hook for up to the advisor's timeout; that wait must
        # not eat the round's own. Typed AFTER the passthrough, so it beats a typed --timeout.
        base = _round_timeout(passthrough)
        if base:
            argv += ["--timeout", str(base + timeout_extra)]
    # The round's own environment: WHICH round this is (the plan hook reads it for its
    # record) and -- for a round of a loop the page shows -- the file the session's
    # activity hook appends its lines to (lib/watch_hook.py). Neither named: no dict at
    # all, and _run_agent spawns with the plain inherited environment it always did.
    extra = {}
    if plan_round:
        extra["QWEN_PLAN_ROUND"] = str(plan_round)
    if activity:
        extra["QWEN_WATCH_ACTIVITY"] = str(activity)
    # The round's inbox (phase 1 messaging): the launcher streams through the driver
    # only when QWEN_INBOX is set, so passing it here is what puts this round on the
    # messaging path; QWEN_INBOX_DEFER=1 goes ONLY between until-done rounds (P2), and
    # only while another round can still follow -- the last possible round defers to no
    # one, its pending notes are swept by the loop's own end (4.7). The deviation audit
    # and every un-messaged call come here without an inbox: today's argv, unchanged.
    if inbox:
        extra["QWEN_INBOX"] = str(inbox)
        if defer:
            extra["QWEN_INBOX_DEFER"] = "1"
    # The loop's msg env (spec 11.3, 12.2): where the qla_msg server keeps this
    # loop's messages, who the loop is called there, which tools it may offer, and
    # (only with ask_main) the asks dir the tool reads the lease from. _run builds
    # the dict once per loop and hands it to every coder round; the deviation
    # audit and every un-inboxed call come without it: today's env, unchanged.
    if msg_env:
        extra.update(msg_env)
    extra_env = extra or None
    for delay in [0] + _backoff():
        time.sleep(delay)
        rc, out, err = _run_agent(argv, extra_env)
        # 3 (preflight failed -- the server went away mid-run) is the same failure
        # as 4 (API error) wearing a different exit code: back off and ask again.
        if rc not in (AGENT_PREFLIGHT, AGENT_APIERR):
            break
    try:
        rec = json.loads(out) if out.strip() else {}
    except ValueError:
        rec = {}
    u = rec.get("usage") or {}
    out = {"rc": rc, "session": rec.get("session_id") or "",
           "result": rec.get("result") if isinstance(rec.get("result"), str) else "",
           "tokens": int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0),
           "denied": [d.get("tool_name") or "?" for d in (rec.get("permission_denials") or [])
                      if isinstance(d, dict)],
           "stderr": err}
    # P6: the additive streaming fields ride into round-N.json so the bench harness can
    # tell a streamed round from an argv one (and conservation checks can count them).
    # Absent on the old path: a record that never carried them gains no key here.
    for key in ("stream", "notes_delivered", "note_ids"):
        if key in rec:
            out[key] = rec[key]
    return out


def _run_agent(argv, extra_env=None):
    """(rc, stdout, stderr) of one agent call. Ctrl-C lets the agent clean up first.

    subprocess.run would SIGKILL the agent on KeyboardInterrupt, before its own
    signal handler could remove the qwen-test worktree. Instead the agent is
    asked to stop (SIGTERM; on POSIX it runs in its own session, so this is the
    only signal it gets) and given STOP_GRACE seconds to clean up before a kill.

    Every agent call runs with QWEN_DEPTH=shallow (and a typed --shallow on its
    command line, which beats a config file): the loop decomposed depth once
    (qwen-agent.sh hands the rounds their switches as typed tokens), and a round
    that re-implied depth would compound it -- review-round a review round,
    nudge on top of a nudge -- until every round is a deep run.
    """
    posix = os.name == "posix"
    env = dict(os.environ)
    env["QWEN_DEPTH"] = "shallow"
    env.update(extra_env or {})
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                         env=env,
                         **({"start_new_session": True} if posix else {}))
    try:
        out, err = p.communicate()
    except KeyboardInterrupt:
        _stop_agent(p, posix)
        raise
    return p.returncode, out or "", err or ""


STOP_GRACE = 20


def _stop_agent(p, posix):
    if p.poll() is None and posix:
        with contextlib.suppress(OSError):
            p.send_signal(signal.SIGTERM)
    # On Windows the console's Ctrl-C already reached the agent: just wait.
    deadline = time.time() + STOP_GRACE
    while True:
        try:
            # communicate, not wait: it drains the pipes, so a chatty agent
            # cannot block on a full pipe while it cleans up.
            p.communicate(timeout=max(0.0, deadline - time.time()))
            return
        except KeyboardInterrupt:
            continue        # a second Ctrl-C does not cut the cleanup short
        except subprocess.TimeoutExpired:
            p.kill()
            with contextlib.suppress(Exception):
                p.communicate(timeout=5)
            return


AUDIT = """Compare the SPEC with the DIFF and list every place the diff does something the
spec says should be different. This is extraction: quote the spec, cite the line.
For each one, say which decision-log entry (D-number) records it, or NONE.

Reply with one block per contradiction, exactly:

## CONTRADICTION
SPEC: <quoted spec text>
CODE: <path:line in the new code>
LOGGED: <D-number, or NONE>

or, if there are none, the single line: NO CONTRADICTIONS

# SPEC

{task}

# DECISION LOG

{log}

# DIFF (against the starting commit)

```diff
{diff}
```
"""
_CONTRA = re.compile(r"^##\s*CONTRADICTION\s*:?\s*$", re.M | re.I)
_AFIELD = re.compile(r"^[ \t>*_-]*\**(SPEC|CODE|LOGGED)\**:[ \t]*\**[ \t]*(.*?)[ \t\r]*$", re.M | re.I)
# A real audit cites more than the one number it was logged under:
# "D2 (also D4, D6, D8, D9)". What matters is that the field STARTS with a
# D-number (only "*" emphasis or backticks around it allowed); the rest is
# prose, and only the first number gets the range check.
_LOGGED_D = re.compile(r"^[*`]*D(\d+)(?:\W|$)", re.I)
MAX_AUDIT_DIFF = 120_000


def _bare(line):
    """A line without markdown emphasis, surrounding space or trailing . ! : -- upper-cased."""
    return re.sub(r"[*_`]", "", line).strip().rstrip(".!:").strip().upper()


def parse_audit(text, n_logged):
    """Unlogged contradiction locations from an audit reply; None if it is unparseable."""
    text = (text or "").replace("```", "")
    heads = list(_CONTRA.finditer(text))
    if not heads:
        return [] if any(_bare(ln) == "NO CONTRADICTIONS" for ln in text.splitlines()) else None
    out = []
    for i, m in enumerate(heads):
        seg = text[m.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        f = {k.lower(): v for k, v in _AFIELD.findall(seg)}
        logged = _LOGGED_D.match(f.get("logged", "").strip())
        if not logged or not 1 <= int(logged.group(1)) <= n_logged:
            out.append(f.get("code") or "(unlocated)")
    return out


# Options that would let the read-only audit change files or widen its tools.
_MUTATING_FLAGS = {"--write": 0, "--all-tools": 0, "--unrestricted": 0,
                   "-t": 1, "--tools": 1, "--toolset": 1, "--permission-mode": 1,
                   # The depth switches shape the coder's rounds; the audit stays the plain
                   # extraction its CONTRADICTION parser expects.
                   "--role-variant": 1, "--subagents-nudge": 0, "--subagents-push": 0}


def _read_only_passthrough(passthrough):
    """The coder's passthrough minus every mutation flag (and its value)."""
    out, skip = [], 0
    for a in passthrough:
        if skip:
            skip -= 1
            continue
        if a in _MUTATING_FLAGS:
            skip = _MUTATING_FLAGS[a]
            continue
        if a.startswith("--") and a.split("=", 1)[0] in _MUTATING_FLAGS and "=" in a:
            continue
        out.append(a)
    return out


def deviation_audit(agent, repo, run_dir, task_text, log, start, passthrough):
    """Unlogged spec contradictions in the diff: ([CODE locations] or None if the reply
    was unusable twice, tokens spent, saved reply files, rc of the last call, its stderr).
    The audit's agent call is a call like any other: rc 2/3/4 end it at once -- the run
    stops with exit 2 (usage) or 4 (server), as a coder round would, and the one retry is only for unparseable
    replies (a timed-out reply counts as unusable and still gets it)."""
    diff = _git(repo, "diff", start)
    for rel in _new_files(repo):
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as fh:
                diff += "\n+++ new file %s\n%s" % (rel, fh.read())
        except OSError:
            continue
    if len(diff) > MAX_AUDIT_DIFF:
        diff = diff[:MAX_AUDIT_DIFF] + "\n[diff truncated]"
    prompt = AUDIT.format(task=task_text, log=decisions.render(log), diff=diff)
    tokens, replies = 0, []
    rc, err = 0, ""
    for _attempt in range(2):          # an unparseable reply gets one fresh retry
        stamp = int(time.time() * 1000)
        while os.path.exists(os.path.join(run_dir, "audit-%d.prompt.md" % stamp)):
            stamp += 1
        ppath = os.path.join(run_dir, "audit-%d.prompt.md" % stamp)
        rpath = os.path.join(run_dir, "audit-%d.reply.md" % stamp)
        _write(ppath, prompt)
        r = call_agent(agent, repo, ppath, None, _read_only_passthrough(passthrough),
                       role="auditor", test=False)
        rc, err = r["rc"], r["stderr"]
        tokens += r["tokens"]
        _write(rpath, r["result"] or "")
        replies.append(rpath)
        if rc in (AGENT_USAGE, AGENT_PREFLIGHT, AGENT_APIERR, AGENT_HARNESS):
            # Refused or dead: no retry can make this call parseable. A harness failure
            # (claude could not be started) was already retried by the launcher.
            return None, tokens, replies, rc, err
        # A timed-out call has no final result to parse; count it as unusable.
        got = None if rc == AGENT_TIMEOUT else parse_audit(r["result"], len(log))
        if got is not None:
            return got, tokens, replies, rc, err
    return None, tokens, replies, rc, err


FEEDBACK_DETAIL_BYTES = 12000     # all failing checks' output excerpts together


def _fails_text(failing):
    """What the coder is told: each failing item, its evidence line, and an excerpt of the
    check's output (so it can see why, not only that), bounded in total."""
    out, left = [], FEEDBACK_DETAIL_BYTES
    for c in failing:
        out.append("FAIL item %d: %s\n  %s" % (c.index, c.text, c.evidence))
        detail = (getattr(c, "detail", "") or "").strip()
        if detail and left > 0:
            block = "  output:\n" + "\n".join("    " + l for l in detail.splitlines())
            block = block.encode("utf-8")[:left].decode("utf-8", "ignore")
            left -= len(block.encode("utf-8"))
            out.append(block)
    return "\n".join(out)


def _new_files(repo):
    out = _git(repo, "ls-files", "-z", "-o", "--exclude-standard")
    return sorted(x for x in out.split("\0") if x)


def _tool_totals(repo, session):
    """{tool: cumulative calls} in the session transcript -- <session id>.jsonl in
    history.transcript_dir(repo) (which honours QWEN_TRANSCRIPT_DIR), counting the
    tool_use blocks of assistant messages. None when no transcript is readable:
    that is a reporting gap, never a run failure."""
    if not session:
        return None
    try:
        rows = list(history._rows(os.path.join(history.transcript_dir(repo),
                                               "%s.jsonl" % session)))
    except OSError:
        return None
    counts = {}
    for row in rows:
        if row.get("type") != "assistant":
            continue
        msg = row.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                name = str(b.get("name") or "?")
                counts[name] = counts.get(name, 0) + 1
    return counts


def _advisor_budget():
    """The call budget the advisor server enforces, as this run would state it. Only ASCII
    digits, at most six of them (the shell's rule), are read as a number: anything else is
    refused here, so the notice never states a budget the shell would refuse."""
    raw = os.environ.get("QWEN_ADVISOR_MAX_CALLS") or "4"
    if any(c not in "0123456789" for c in raw):
        raise ValueError("QWEN_ADVISOR_MAX_CALLS is not a whole number")
    if len(raw) > 6:
        raise ValueError("QWEN_ADVISOR_MAX_CALLS is longer than six characters")
    return str(int(raw))


def _advisor_asks_off():
    """QWEN_ADVISOR_MAX_CALLS=0: the agent's ask is off. The loop's own rescue is not."""
    return _advisor_budget() == "0"


def _asks_text():
    """The agent's ask budget as the startup line and report.md state it."""
    if _advisor_asks_off():
        return "0 (off)"
    return "at most %s across the run" % _advisor_budget()


def _advisor_lines(advisor):
    """report.md's advisor lines for (model, state dir), read from the ONE state dir
    every coder round of this run wrote into: the counts are for the whole run, not for
    the last round. A call log that cannot be read is no calls, never a run failure."""
    model, state_dir = advisor
    recs = []
    try:
        with open(os.path.join(state_dir, "calls.jsonl"), encoding="utf-8") as fh:
            recs = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        recs = []
    return ["model: %s" % model,
            "asks: %s" % _asks_text(),
            "calls: %d" % len(recs),
            "cost_usd: %g" % sum(r.get("cost_usd") or 0 for r in recs),
            "unavailable: %d" % sum(1 for r in recs if r.get("unavailable"))]


def _advisor_timeout():
    """QWEN_ADVISOR_TIMEOUT as the advisor server reads it: whole seconds above 0, else 600."""
    try:
        n = int(os.environ.get("QWEN_ADVISOR_TIMEOUT") or 600)
    except ValueError:
        return 600
    return n if n > 0 else 600


def _round_timeout(passthrough):
    """The --timeout a round runs with: a typed one (the last wins), else QWEN_TIMEOUT, else
    1800. None when the run has no limit (--no-timeout) or the value is not a whole number."""
    if "--no-timeout" in passthrough:
        return None
    raw = os.environ.get("QWEN_TIMEOUT") or "1800"
    for i, a in enumerate(passthrough):
        if a == "--timeout" and i + 1 < len(passthrough):
            raw = passthrough[i + 1]
        elif a.startswith("--timeout="):
            raw = a.split("=", 1)[1]
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if n > 0 else None


def _plan_records(plan_dir):
    """The hook's records in <plan dir>/plan.jsonl; an unreadable line is no record."""
    out = []
    try:
        with open(os.path.join(plan_dir, "plan.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


def _keep_gate_records(plan_dir, run_dir):
    """Copy the hook's plan-gate records (the held re-issue after the advice) into
    claude-calls.jsonl before the plan dir goes. Best effort: a log, never a failure."""
    gate = [r for r in _plan_records(plan_dir) if r.get("call") == "plan-gate"]
    if not gate or not run_dir:
        return
    with contextlib.suppress(OSError):
        with open(os.path.join(run_dir, "claude-calls.jsonl"), "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in gate))


def _keep_call_logs(run_dir, **dirs):
    """Copy every Claude call record (model, seconds, cost, tools, turns) into
    claude-calls.jsonl before the state dirs go, each named by its `call`: plan, ask (the
    agent's ask tool) or rescue (the loop's call after a failing round). Best effort."""
    if not run_dir:
        return
    out = []
    for name, d in dirs.items():
        if not d:
            continue
        call = "ask" if name == "advisor" else name
        with contextlib.suppress(OSError):
            with open(os.path.join(d, "calls.jsonl"), encoding="utf-8") as fh:
                for ln in fh:
                    with contextlib.suppress(ValueError):
                        out.append(json.dumps(dict(json.loads(ln), call=call)) + "\n")
    if out:
        with contextlib.suppress(OSError):
            with open(os.path.join(run_dir, "claude-calls.jsonl"), "a", encoding="utf-8") as fh:
                fh.write("".join(out))


def _plan_spent(plan_dir):
    """Has the one plan call been made? advisor_mcp.ask writes `count` before it launches
    claude and the hook appends its record afterwards: either one means yes."""
    return advisor_mcp._count(plan_dir) >= 1 or bool(_plan_records(plan_dir))


PLAN_TIMEOUT_NOTE = "plan call ran into the round timeout"


def _plan_lines(plan, recs):
    """(header lines, `## Plan` section lines) of report.md for a --plan run: the model and
    what the hook did, read from the records in claude-calls.jsonl. Without a record the
    run never wrote a file, so nothing was held."""
    if not plan:
        return [], []
    rec = recs[0] if recs else None
    called = bool(rec and rec.get("called"))
    why = (rec.get("skipped_reason") if rec else "no write") or "unknown"
    if called:
        cost = rec.get("cost_usd")
        head = ["plan: %s" % plan,
                "plan call: round %s, %s %s, digest %s chars (%s), %s" % (
                    rec.get("round"), rec.get("tool"), rec.get("path"), rec.get("digest_chars"),
                    "cut" if rec.get("cut") else "uncut",
                    "$%g" % cost if isinstance(cost, (int, float)) else "$?")]
    else:
        head = ["plan: not called (%s)" % why]
    sec = ["## Plan", "", "model: %s" % plan, "called: %s" % ("yes" if called else "no")]
    if rec:
        sec.append("round: %s" % rec.get("round"))
    if not called:
        sec.append("skipped: %s" % why)
    if called:
        sec += ["", "### Advice before the first write", "", (rec.get("advice") or "-")]
    if rec and rec.get("reply"):
        sec += ["", "### The round's reply (start)", "", rec["reply"]]
    return head, sec + [""]


# --rescue: the supervisor's own Claude call after a failing round.
RESCUE_Q = ("The agent's last round failed the checks below. Answer as a numbered list: "
             "1. The most likely cause, naming the specific mistake and the line or input "
             "it concerns. 2. The change to make. 3. RUN: the one check that proves it.")
ADVICE_BLOCK = """

# Advice from a stronger model on these failures

{advice}

REQUIRED REPLY.
1. Number each point in the advice above.
2. For each point, apply it and run the check it names, OR reject it with evidence from
   this repository (path:line or test output). Your memory of the task or of a library is
   not evidence.
3. Begin your reply with this block, one line per point:
ADVICE RESPONSE:
1. DONE <evidence>
2. REJECTED <evidence>
4. Then continue the work. End with visible text."""
_CUT_MARK = 40                      # room for "\n[... N characters cut]"
_ATTACH_MAX = 1000000               # never attach a file this big (large repositories can hold model files)


def _cut(text, n):
    if len(text) <= n:
        return text
    if n <= 0:
        return "[... %d characters cut]" % len(text)
    return text[:n] + "\n[... %d characters cut]" % (len(text) - n)


def harness_context(fails, diff, task, limit=advisor_mcp.MAX_CONTEXT):
    """The rescue's context: failing output first (it is what the advice is about),
    then the round's diff, then the task, each cut to fit `limit` in that priority."""
    heads = ("FAILING CHECKS:\n", "\n\nDIFF SINCE THE START OF THE RUN:\n", "\n\nTHE TASK:\n")
    room = limit - sum(len(h) for h in heads) - 3 * _CUT_MARK
    f = _cut(fails, min(6000, room))
    t = _cut(task, max(0, min(2000, room - len(f))))
    d = _cut(diff, max(0, room - len(f) - len(t))) if diff else "(no changes)"
    return (heads[0] + f + heads[1] + d + heads[2] + t)[:limit]


def changed_files(repo, start, n=5):
    """Up to n files the run changed, most-changed first: tracked text changes from
    `git diff --numstat` (binary ones show '-' and are skipped), then untracked text files
    under _ATTACH_MAX bytes. Relative to repo. Secret-looking paths are never candidates:
    an attachment is the file's whole content, which is exactly what must not leave."""
    rows = []
    for line in _git(repo, "diff", "--numstat", start).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]) + int(parts[1]), parts[2]))
    rows.sort(key=lambda x: -x[0])
    out = [p for _, p in rows if not advisor_mcp.looks_secret(p)]
    for rel in _git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        if advisor_mcp.looks_secret(rel):
            continue
        path = os.path.join(repo, rel)
        try:
            if os.path.getsize(path) > _ATTACH_MAX:
                continue
            with open(path, "rb") as fh:
                if b"\0" in fh.read(8192):
                    continue
        except OSError:
            continue
        out.append(rel)
    return out[:n]


def _check_files(items, failing, repo):
    """The files a failing check itself runs: words of a failing `cmd`/`test` check's
    argument that name an existing regular file of the repo (relative, no `..`, no
    secret). The script that just failed is the first thing the advice should see."""
    by_index = {it.index: it for it in items}
    out = []
    for c in failing:
        it = by_index.get(c.index)
        if it is None or it.kind not in ("cmd", "test"):
            continue
        # Every cmd/test argument reaching here is splittable: taskfile.parse checks
        # cmd arguments with shlex, and a test argument that would not split already
        # failed in run_checks -- long before this failing item existed.
        for tok in shlex.split(it.arg):
            if (tok in out or os.path.isabs(tok)
                    or ".." in tok.replace("\\", "/").split("/")
                    or advisor_mcp.looks_secret(tok)):
                continue
            if os.path.isfile(os.path.join(repo, tok)):
                out.append(tok)
    return out


def _attachments(check_files, repo, start, n=5):
    """The rescue's files: the failing checks' own scripts first, then what the
    run changed, deduplicated, at most n in all (advisor_mcp takes no more than 5)."""
    out = []
    for p in list(check_files) + changed_files(repo, start):
        if p not in out:
            out.append(p)
    return out[:n]


def claude_tools_for(call):
    """Do the read-only tools go with this Claude call (plan, ask or rescue)? On by default;
    QWEN_CLAUDE_TOOLS=0 turns them off for every call. QWEN_ADVISOR_TOOLS is a bench-only
    comma list of scopes that narrows it: 1 = plan+rescue, plan, rescue (alias fail), ask;
    unknown parts are ignored."""
    if os.environ.get("QWEN_CLAUDE_TOOLS") == "0":
        return False
    raw = os.environ.get("QWEN_ADVISOR_TOOLS") or ""
    if not raw.strip():
        return True
    scopes = {p.strip() for p in raw.split(",")}
    if "fail" in scopes:
        scopes.add("rescue")
    if "1" in scopes:
        scopes.update(("plan", "rescue"))
    return call in scopes


def _secret_exclude(repo, start):
    """(secret-named changed paths, git pathspec) -- the no-secret-leaves-the-machine
    rule every diff of this loop is cut by. Every diff under this rule runs with
    --no-renames: rename detection would list only the new name, so a renamed
    secret would slip past the pathspec, its old content riding along."""
    # -z, not --name-only's lines: porcelain would octal-quote a non-ASCII name
    # (core.quotePath), and an escaped pathspec matches nothing -- the secret it
    # names would stay in the diff.
    secrets = [p for p in _git(repo, "diff", "--no-renames", "--name-only", "-z", start).split("\0")
               if p and advisor_mcp.looks_secret(p)]
    # A magic pathspec's body matches as a GLOB: without literal, a secret named
    # key[1].pem would not match :(exclude)key[1].pem ([1] is a one-char class).
    return secrets, (["--"] + [":(exclude,literal)%s" % p for p in secrets]
                     if secrets else [])


def _secrets_left(repo, start, spec):
    """Trust but verify: bytes no text can carry (a name that is not valid UTF-8
    reaches this process with replacements) defeat even a literal pathspec. True
    when a secret-named changed path would still sit in the excluded diff."""
    return any(advisor_mcp.looks_secret(p)
               for p in _git(repo, "diff", "--no-renames", "--name-only", "-z", start, *spec).split("\0")
               if p)


def _diffstat(repo, start):
    """The ask's "changed files:" block (spec 4.3): git diff --stat from the start
    commit, kept under the rescue's secret rule and cut to 40 lines. When a secret
    path cannot be excluded the ask is handed the refusal line, never the stat."""
    secrets, spec = _secret_exclude(repo, start)
    if secrets and _secrets_left(repo, start, spec):
        return "(diff stat omitted: a secret file could not be excluded)"
    return "\n".join(_git(repo, "diff", "--no-renames", "--stat", start, *spec).splitlines()[:40])


def rescue_advice(model, state_dir, budget, log_path, repo, start, fails, task, check_files=()):
    """One rescue call through advisor_mcp.ask, on the rescue's OWN state dir and
    budget (the local model's and the advisor's count are never touched). (advice or None, info).

    No secret leaves the machine: every changed path advisor_mcp.looks_secret names is
    kept out of the diff (by pathspec) and out of the new-file list, and _attachments
    gets the files the failing checks name (check_files) ahead of the run's changes."""
    env = dict(os.environ)
    env.update({"QA_ADVISOR_MODEL": model, "QA_ADVISOR_STATE": state_dir,
                "QA_ADVISOR_MAX_CALLS": str(budget),
                "QA_ADVISOR_TIMEOUT": os.environ.get("QWEN_ADVISOR_TIMEOUT") or "600",
                "QA_ADVISOR_LOG": log_path or "", "QA_CLAUDE_CALL": "rescue",
                "QA_ADVISOR_CLAUDE": (os.environ.get("QWEN_ADVISOR_CLAUDE")
                                      or os.environ.get("QWEN_CLAUDE_BIN") or "claude")})
    env["QA_ADVISOR_TOOLS"] = "1" if claude_tools_for("rescue") else ""
    try:
        secrets, spec = _secret_exclude(repo, start)
        diff = _git(repo, "diff", "--no-renames", start, *spec)
        if secrets and _secrets_left(repo, start, spec):
            # A secret-named file would still sit in the diff: no diff goes out
            # at all rather than that file's content.
            diff = "(diff omitted: a changed file with a secret name could not be excluded)"
        new = [p for p in _git(repo, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
               if p and not advisor_mcp.looks_secret(p)]
        if new:
            diff += "\nNew files (not shown above):\n" + "\n".join(new) + "\n"
        text = advisor_mcp.ask(RESCUE_Q, harness_context(fails, diff, task),
                               _attachments(check_files, repo, start), env, repo)
    except Exception as e:      # Refused, Unavailable, anything: the loop goes on without it
        return None, {"called": False, "skipped_reason": "%s: %s" % (type(e).__name__, e),
                      "cost_usd": None}
    cost = None
    try:
        with open(os.path.join(state_dir, "calls.jsonl"), encoding="utf-8") as fh:
            lines = [ln for ln in fh if ln.strip()]
        cost = json.loads(lines[-1]).get("cost_usd") if lines else None
    except (OSError, ValueError):
        pass
    return text, {"called": True, "skipped_reason": None, "cost_usd": cost}


# ------------------------------------------------------------- steering inbox (phase 1)
# The loop owns RUN/inbox/ (spec 4.2/K2): every round of it is steerable while the loop
# runs, and the loop -- not any round -- opens and closes it. QWEN_STREAM=0 keeps the
# baseline layout exactly: no inbox is created, no QWEN_INBOX is passed (P5).

def _run_inbox_init(run_dir):
    """Create RUN/inbox/ (P3) and return its path, or None when this loop runs without
    messaging: QWEN_STREAM=0, or an inbox that cannot be built (the loop then runs
    exactly as it did before notes existed -- an inbox is never a reason to fail)."""
    if os.environ.get("QWEN_STREAM", "1") == "0":
        return None
    inbox = os.path.join(run_dir, "inbox")
    try:
        notes.init_inbox(inbox)             # new/ delivered/ undelivered/ (0700), and a
                                            # stale .closed removed: resume-safe (P3)
    except (notes.NotesError, OSError):
        return None
    return inbox


# ------------------------------------------ the question relay (spec 11.3, 12.3)
# While a round runs, its ask_main questions wait in RUN/msg/out/new/ -- the tool
# queued them there and refused or accepted nothing else (spec 12.4). A daemon
# relay thread turns them into asks for the main session (asks.admit_question owns
# the lease / open-question / run-limit checks, spec 11.3) once a second, and a
# relay-side refusal answers the asker with a harness note back into the loop's
# inbox (spec 12.4). _close_run_inbox owns its end: stop, join, and one final pass
# that drops everything still queued (spec 12.3). The handle is module-level
# because _close_run_inbox -- called by every exit path, the finally and the
# os._exit included -- must reach it without threading it through any signature.

RELAY_POLL = 1.0                    # seconds between relay passes (a test hook)
_RELAY_LOCK = threading.Lock()
_RELAY = None                       # the live loop's relay handle, or None


def _relay_pass(run_dir, msg_dir, loop_id):
    """One relay pass: every queued out/new item is taken; questions go to
    asks.admit_question, a run_limit or no_listener drop (the lease expired
    between the tool call and admission) answers the asker with a harness note --
    an open_question drop sends none, spec 12.4 -- and any other kind is taken and
    ignored: an until-done loop has no shares. Errors are per item: one broken
    file never costs the rest of the pass."""
    try:
        ids = msgdir.list_out(msg_dir)
    except Exception:
        return
    inbox = os.path.join(run_dir, "inbox")
    for note_id in ids:
        try:
            rec = msgdir.take_out(msg_dir, note_id)
            if rec is None or rec.get("kind") != "question":
                continue
            status, reason = asks.admit_question(run_dir, loop_id, msg_dir, rec,
                                                 asks.ask_main_max())
            if status == "dropped" and reason in ("run_limit", "no_listener"):
                notes.queue_note(inbox, loop_id,
                                 "your question was not sent (%s); decide yourself "
                                 "and say what you assumed." % reason,
                                 sender="harness", kind="harness")
        except Exception:
            continue


def _question_relay(run_dir, msg_dir, loop_id, stop_event):
    """The relay thread's body: one pass a second until asked to stop. An
    exception inside a pass is swallowed -- a relay never kills the loop."""
    while not stop_event.wait(RELAY_POLL):
        try:
            _relay_pass(run_dir, msg_dir, loop_id)
        except Exception:
            pass


def _start_relay(run_dir, msg_dir, loop_id):
    """Open the loop's relay handle and start its daemon thread. Called at loop
    start, once the msg dir, the asks layout and the page registration all stand:
    the loop needs a folder to ask from, a layout to ask into and an address. A
    handle left live by a loop that never reached its close is stopped and drained
    first: one handle names one relay, so an orphaned thread must never keep
    polling an ended run beside this one."""
    global _RELAY
    _stop_relay()
    stop = threading.Event()
    th = threading.Thread(target=_question_relay,
                          args=(run_dir, msg_dir, loop_id, stop), daemon=True)
    with _RELAY_LOCK:
        _RELAY = {"thread": th, "stop": stop, "run_dir": run_dir,
                  "msg_dir": msg_dir, "loop_id": loop_id}
    th.start()


def _stop_relay():
    """The relay's end, claimed once: the first caller takes the handle (a second
    _close_run_inbox finds none and does nothing more), asks the thread to stop,
    gives it 5 s, then runs one final pass in the calling thread: every question
    still in out/new/ is dropped as run_ended (spec 12.3). Admitted questions
    nobody claimed stay in asks/new/ -- the .ended marker the loop stamps makes
    --next-ask answer 11 for them, as it does for failing-round asks."""
    global _RELAY
    with _RELAY_LOCK:
        handle = _RELAY
        _RELAY = None
    if handle is None:
        return
    handle["stop"].set()
    with contextlib.suppress(Exception):
        handle["thread"].join(timeout=5)
    try:
        ids = msgdir.list_out(handle["msg_dir"])
    except Exception:
        return
    for note_id in ids:
        try:
            rec = msgdir.take_out(handle["msg_dir"], note_id)
            if rec is None or rec.get("kind") != "question":
                continue
            asks.drop_question(handle["run_dir"], handle["loop_id"],
                               handle["msg_dir"], rec, "run_ended")
        except Exception:
            continue


def _drain_inbox(inbox, reason, msg_dir=None):
    """The between-rounds drain (K5): every pending note (fresh or deferred by the
    last round) is validated with lib/notes.py, moved to delivered/ and logged
    `delivered: <reason>`; each one rides into the round prompt as
    notes.render_note(body) -- the same text the stream driver forwards, so a
    deferred note and a streamed note look the same -- in time order, one block
    per note, under the heading the agent sees. '' only when nothing was pending
    at all: taken notes always leave the heading, so a round whose every ask was
    marker-refused still reads differently from one that had no notes. With a
    msg_dir (spec 12.2) the drain marks and counts the way the stream driver does
    (spec 12.2): an `ask` body gets its seen/ask-<id> marker BEFORE it is rendered
    into the prompt -- a marker that cannot be written keeps the ask OUT of the
    prompt, swept `undelivered: marker_failed` with notes' own sweeper (the same
    logging the driver's forward uses) and a stderr warning -- and every `note`
    or `ask` body (a missing kind is a note) bumps seen/main-count, the counter
    that closes an open ask_main question; `share` and `harness` bodies are
    rendered but neither marked nor counted. Neither the marker nor the counter
    can fail the drain: an error there costs a line of reporting, never the
    round. While the side lane is on (it needs the msg dir) an ask is not drained
    at all: it stays in new/ for the round's driver, which answers it on the side."""
    if inbox is None:
        return ""
    side = msg_dir is not None and notes.side_ask_on()
    try:
        taken = notes.take_pending(inbox, reason, skip_kinds=("ask",) if side else ())
    except (notes.NotesError, OSError):     # a drain that cannot read (a symlinked or
        return ""                           # otherwise unusable inbox) must not eat
                                            # the round it was draining for
    if not taken:
        return ""
    parts = ["", "", "Notes from the main session", ""]
    warned = False
    for body in taken:
        kind = body.get("kind")
        if kind is None:
            kind = "note"                   # a phase 1 body is a plain note
        if msg_dir is not None and kind == "ask":
            note_id = body["id"]
            try:
                msgdir.mark_ask_seen(msg_dir, note_id)
            except (msgdir.MsgError, OSError) as e:
                with contextlib.suppress(OSError):    # a dead terminal takes the
                    print("until-done: ask %s not delivered: the seen marker could "
                          "not be written (%s); it stays out of the prompt"
                          % (note_id, e), file=sys.stderr)   # warning, not the drain
                with contextlib.suppress(Exception):
                    notes.sweep_undelivered(inbox, note_id, "marker_failed",
                                            os.path.join(inbox, notes.DELIVERED,
                                                         "%s.json" % note_id))
                continue
        if msg_dir is not None and kind in ("note", "ask"):
            try:
                msgdir.bump_main_count(msg_dir)
            except (msgdir.MsgError, OSError) as e:
                if not warned:              # the counter is bookkeeping: one warning
                    warned = True
                    with contextlib.suppress(OSError):
                        print("until-done: main-count not bumped (%s)" % e,
                              file=sys.stderr)
        parts.append(notes.render_note(body))
        parts.append("")
    return "\n".join(parts)


def _close_run_inbox(inbox):
    """The loop's end-of-run sweep (4.7): write `.closed`, move what still waits in
    new/ to undelivered/ and log each `undelivered: loop_ended`. close_inbox is the one
    place `.closed` is written and it is idempotent, so every reporting exit, the
    finally and the os._exit path all call it and only the first one sweeps. The
    question relay goes FIRST (spec 12.3): it is stopped, joined and drained before
    the sweep, so no pass queues a note the closed inbox will never deliver. The
    loop's msg dir (RUN/msg, beside the inbox) has its stale replies/*.tmp swept
    with the run too (spec 12.2); errors there are ignored."""
    _stop_relay()
    if inbox is None:
        return
    try:
        notes.close_inbox(inbox, "loop_ended")
    except (notes.NotesError, OSError):
        pass
    try:
        msgdir.sweep_stale_tmp(msgdir.loop_msgdir(
            os.path.dirname(os.path.abspath(str(inbox)))))
    except Exception:
        pass                                           # housekeeping, never the loop


def _steering_rows(inbox):
    """The `## Steering notes` rows for report.md (K5): one per note ever logged, its
    latest state (with its reason, and for an urgent note what it stopped), the local
    time, the id and the 80-character preview. Empty when the inbox holds no log at all -- then the section is absent."""
    if inbox is None:
        return []
    states, order = notes.latest_states(inbox)
    rows = []
    for note_id in order:
        rec = states[note_id]
        label = notes.state_label(rec)
        if rec.get("state") == "delivered" and rec.get("urgent") is True:
            steered = "delivered, steered now"
            if rec.get("interrupted") is True and isinstance(rec.get("tool"), str):
                steered += " (stopped %s)" % rec["tool"]
            label = steered + label[len("delivered"):]
        rows.append("%s  %s  %s  %s" % (notes.fmt_clock(rec.get("t") or time.time()),
                                        label, note_id,
                                        notes.preview(notes.note_text(inbox, note_id))))
    return rows


# ------------------------------------------------------------- asks (spec 10)
# A failing round of a loop the main session is listening to asks instead of
# flailing on (spec 10.3): the ask lands in RUN/asks/new/ and the loop goes on at
# once -- it never waits for an answer. lib/asks.py owns the storage; these are
# the loop's own side of it: the layout gate, the end marker, and the report row.

def _asks_init(run_dir, has_cmd) -> bool:
    """Open the ask layout for this run (asks.init_run): True when RUN/asks/ and
    RUN/amend/ stand. It follows the inbox -- False whenever run_inbox is None
    (QWEN_STREAM=0, or an inbox that could not be built: the no-messaging baseline
    creates no ask dirs at all, P5) -- and asks.init_run never raises: a layout
    that cannot be built asks nothing of the run."""
    if os.environ.get("QWEN_STREAM", "1") == "0":
        return False
    if not os.path.isdir(os.path.join(run_dir, "inbox")):
        return False                      # no inbox of this run: no asks either
    return asks.init_run(run_dir, has_cmd)


def _write_ended(run_dir) -> None:
    """Stamp RUN/asks/.ended (spec 4.1), the marker a --next-ask waiter reads as
    "the loop is over". Idempotent, never raises, and it never creates asks/: with
    the folder missing (stream off, or an init that refused) it writes nothing."""
    if not run_dir:
        return
    with contextlib.suppress(OSError, asks.AsksError):
        if not os.path.isdir(os.path.join(run_dir, asks.ASKS_DIR)):
            return                        # _write_ended never makes asks/
        asks.safe_write(asks.ended_path(run_dir), b"")


def _ask_lines(run_dir) -> list[str]:
    """report.md's ask-main row (spec 10.5, 12.8): one line counting this
    run's ask events off asks/log.jsonl -- written, claimed, amends applied,
    amends rejected. `claimed` counts the FAILING-ROUND asks only: a `claimed`
    event whose `kind` is absent (pre-question logs wrote none) or "round"; a
    `claimed kind="question"` is an answered question and rides on the second
    line -- `questions: admitted N, dropped N, answered N` -- present whenever
    any question_admitted or question_dropped event exists. The trigger is any
    EVENT, not any line: a record is an event only as asks.log_event writes one
    (a JSON object with a string "ev"), so a torn or planted line is a reporting
    gap, not a row for a run that never asked. [] likewise when the log cannot be
    read: a gap, never a run failure."""
    counts = {"written": 0, "claimed": 0, "amend_applied": 0, "amend_rejected": 0}
    q_counts = {"admitted": 0, "dropped": 0, "answered": 0}
    try:
        with open(os.path.join(run_dir, asks.ASKS_DIR, asks.LOG_FILE),
                  encoding="utf-8") as fh:
            lines = fh.readlines()
    except (OSError, ValueError):    # ValueError: undecodable bytes -- the log is
        return []                    # another process's file too (the `claimed`
                                     # rows come from the answerer's CLI)
    seen = False
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue                 # a torn write mid-append is not an event
        # log_event's own shape: {"t","ev",...}. Anything else (a bare number,
        # a list, a dict without a string "ev") is not a record of an event.
        ev = rec.get("ev") if isinstance(rec, dict) else None
        if not isinstance(ev, str):
            continue
        seen = True
        if ev == "claimed":
            kind = rec.get("kind")
            if kind is None or kind == "round":
                counts["claimed"] += 1        # the report's claimed row: round asks
            elif kind == "question":
                q_counts["answered"] += 1     # an answered question ask
        elif ev in counts:
            counts[ev] += 1
        elif ev == "question_admitted":
            q_counts["admitted"] += 1
        elif ev == "question_dropped":
            q_counts["dropped"] += 1
    if not seen:
        return []
    rows = ["ask-main: written %d, claimed %d, amends applied %d, rejected %d"
            % (counts["written"], counts["claimed"],
               counts["amend_applied"], counts["amend_rejected"])]
    if q_counts["admitted"] or q_counts["dropped"]:
        rows.append("questions: admitted %d, dropped %d, answered %d"
                    % (q_counts["admitted"], q_counts["dropped"],
                       q_counts["answered"]))
    return rows


def _report(run_dir, *, reason, code, rounds, session, tokens, results, log, start, repo, denied=(),
            agent_err="", notes=(), tools=None, transcript_found=False, switches=(), depth=None,
            advisor=None, plan=None, rescue=None, amendments=None):
    diff = _git(repo, "diff", start)
    new = _new_files(repo)
    for rel in new:
        # --no-index exits 1 when the files differ; that is the normal case here.
        diff += subprocess.run(["git", "-C", repo, "diff", "--no-index", "--", os.devnull, rel],
                               capture_output=True, encoding="utf-8", errors="replace").stdout
    _write(os.path.join(run_dir, "diff.patch"), diff)
    rows = ["| %d | %s | %s | %s |" % (r.index, r.text.replace("|", "/"), r.status,
                                       " ".join(r.evidence.split()).replace("|", "/")[:160]) for r in results]
    # Per-tool totals over the run, most-used first (names break ties: the order
    # is stable for a human re-reading the report). Without a readable transcript
    # the section says so instead of pretending nothing was used.
    tool_lines = (["| tool | calls |", "|---|---|"] +
                  ["| %s | %d |" % (name, cnt) for name, cnt in
                   sorted((tools or {}).items(), key=lambda kv: (-kv[1], kv[0]))]
                  ) if transcript_found else ["(no transcript found)"]
    # The rescue calls, one record per attempt (advice and reply None when the next
    # round never ran). `calls` counts only the records whose ask went out; the attempts
    # that were skipped without a call are `skipped`, so the money line never hides a
    # round that went unasked. Every record carries its `call` (plan, plan-gate, rescue);
    # the per-call logs merged in at the end of the run have no `called` and are not
    # these. Unreadable records are no records -- a reporting gap, never a run failure.
    calls_path = os.path.join(run_dir, "claude-calls.jsonl")
    run_recs = []
    try:
        with open(calls_path, encoding="utf-8") as fh:
            run_recs = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        run_recs = []
    run_recs = [r for r in run_recs if isinstance(r, dict) and "called" in r]
    plan_recs = [r for r in run_recs if r.get("call") == "plan"]
    rescue_recs = [r for r in run_recs if r.get("call") == "rescue"]
    plan_head, plan_section = _plan_lines(plan[0] if plan else None, plan_recs)
    # K5: the loop read RUN/inbox/notes.jsonl for this -- every note the loop ever
    # logged, with its latest state, present only when at least one note exists.
    steering = _steering_rows(os.path.join(run_dir, "inbox"))
    rescue_called = sum(1 for r in rescue_recs if r.get("called"))
    rescue_lines = (["rescue: %s" % rescue,
                     "rescue calls: %d" % rescue_called,
                     "rescue skipped: %d" % (len(rescue_recs) - rescue_called),
                     "rescue cost_usd: %g" % sum(r.get("cost_usd") or 0 for r in rescue_recs)]
                    if rescue else [])
    # The asks this run wrote and what the main session did with them (spec 10.5):
    # their own rows, present whenever the asks log holds an event -- a run that
    # asked gets the section even without --advisor or --rescue.
    ask_rows = _ask_lines(run_dir)
    # Spec 10.4: the amendments the loop applied (k, local time, full
    # diff), the ones it rejected (local time, enum reason -- never parser text
    # or task lines) and the pending.md its end never reached. The section is
    # there only when at least one of the three has something to say.
    amend_applied, amend_rejected, unapplied = amendments if amendments else ([], [], None)
    amend_lines = []
    for k, clock, amend_diff in amend_applied:
        amend_lines += ["### Amendment %d (%s)" % (k, clock), "", "```diff",
                        *amend_diff.rstrip("\n").splitlines(), "```", ""]
    if amend_rejected:
        amend_lines += ["### Rejected", ""]
        amend_lines += ["- %s: %s" % (clock, reason) for clock, reason in amend_rejected]
        amend_lines += [""]
    if unapplied:
        amend_lines += ["### Unapplied", "", unapplied, ""]
    if amend_lines:
        amend_lines = ["", "## Checklist amendments", "", *amend_lines]
    text = "\n".join([
        "# until-done report", "",
        "stop: %s (exit %d)" % (reason, code),
        "rounds: %d" % rounds,
        "session: %s" % (session or "(none)"),
        "tokens: %d" % tokens,
        "denied tool calls: %d%s" % (len(denied), " (%s)" % ", ".join(sorted(set(denied))) if denied else ""),
        "start commit: %s" % start,
        *(["depth: %s" % depth] if depth else []),
        *(["switches: %s" % ", ".join(switches)] if switches else []),
        *plan_head, "",
        "## Checklist", "", "| # | item | status | evidence |", "|---|---|---|---|", *rows, "",
        "## Tool use", "", *tool_lines, "",
        # Only an --advisor or --rescue run (or one that wrote asks) gets the section:
        # what the options spent, over every round. The rescue lines count its own calls
        # from the run's record file; they never mix with the agent's counts above (a
        # separate budget on a separate dir).
        *(["## Claude calls", "", *(_advisor_lines(advisor) if advisor else []),
           *rescue_lines, *ask_rows, ""] if advisor or rescue or ask_rows else []),
        *(["### Rescue after failing rounds", "",
           *["- round %d: %s\n\n  advice:\n\n  %s\n\n  next reply (start):\n\n  %s\n" % (
               h["round"], "asked" if h["called"] else "skipped (%s)" % h["skipped_reason"],
               (h.get("advice") or "-").replace("\n", "\n  "),
               (h.get("reply") or "-").replace("\n", "\n  ")) for h in rescue_recs]]
          if rescue_recs else []),
        *plan_section,
        "## Decision log", "", decisions.render(log), "",
        "## Diff", "", "```", _git(repo, "diff", "--stat", start).rstrip(), "```",
        *(["new files:"] + ["  %s" % f for f in new] if new else []),
        # What the agent itself complained about when it refused to run at all.
        *(["", "## Agent stderr", "```", *agent_err.splitlines()[:20], "```"] if agent_err else []),
        *(["", "## Notes", *notes] if notes else []),
        *(["", "## Steering notes", *steering] if steering else []),
        *amend_lines,
        "full diff: %s" % os.path.join(run_dir, "diff.patch"), ""])
    path = os.path.join(run_dir, "report.md")
    _write(path, text)
    return path


def _add_note(path, note):
    """Append one line to report.md's `## Notes` section, opening that section when the
    report was written without notes. A cleanup that fails after the report exists is
    still worth reporting, and report.md is what the caller reads; the note goes before
    the final `full diff:` line, exactly where _report writes the others."""
    if not path:
        return
    with contextlib.suppress(OSError):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        at = next((i for i, ln in enumerate(lines)
                   if ln.startswith("full diff: ")), len(lines))
        lines[at:at] = [note] if "## Notes" in lines else ["", "## Notes", note]
        _write(path, "\n".join(lines) + "\n")


def _switches(o):
    """The depth switches of this run, as report.md lists them (none: no line)."""
    out = []
    if getattr(o, "probe", False):
        out.append("probe")
    if getattr(o, "review_round", False):
        out.append("review_round")
    if getattr(o, "plan", None):
        out.append("plan")
    pt = list(o.passthrough)
    for i, a in enumerate(pt):
        if a == "--role-variant" and i + 1 < len(pt):
            out.append("role_variant=%s" % pt[i + 1])
        elif a.startswith("--role-variant="):
            out.append("role_variant=%s" % a.split("=", 1)[1])
        elif a == "--subagents-nudge":
            out.append("subagents_nudge")
        elif a == "--subagents-push":
            out.append("subagents_push")
    return out


def _watch_start(title, run_dir, max_rounds):
    """Put this until-done loop on the watch page (lib/watch.py) and print its link, so
    the session that started the loop knows where to look at it. The rounds' own
    qwen-agent calls are this process's children: register() put QWEN_WATCH_CHILD=1 into
    the environment, so no round registers a run of its own.

    BEST EFFORT, like every watch call a launcher makes: a page that cannot be reached
    costs one `watch: ...` warning line on stderr and never changes the run's exit code.
    The id comes back for _watch_end (None: the page is off, this is a registered run's
    child, or registering failed -- finish() is then a no-op)."""
    run_id = None
    try:
        run_id = watch.register("until-done", title, run_path=run_dir, pid=os.getpid(),
                                max_rounds=max_rounds)
        if run_id:
            # the same bare `watch: <url>` the runner and the single-shot script print; its
            # own guard, because a junk QWEN_WATCH_PORT makes url() raise once the pointer
            # is written -- the loop is on the page then, and must not be reported as absent
            try:
                print("watch: %s" % watch.url(run_id), file=sys.stderr)
            except Exception as e:
                watch._warn("the page link failed (%s); the loop is registered, id %s"
                            % (e, run_id))
    except Exception as e:
        watch._warn("the run could not be registered (%s); the loop goes on without the "
                    "page" % e)
    return run_id                     # the id survives a link that could not be printed,
                                      # so _watch_end still closes the pointer


def _watch_title(task_path, with_name=True):
    """The loop's page title: a short description taken from the task file's OWN text
    and its name kept at the end -- "<description> (<file name>)", or just the file
    name when watch.describe() finds nothing (or the file cannot be read: a title is
    never a reason to fail the run, so this is best effort all the way down).
    with_name=False drops the "(<file name>)" suffix; an ask already has a task line."""
    name = os.path.basename(str(task_path))
    try:
        desc = watch.describe(task_path)
    except Exception as e:
        watch._warn("the title description failed (%s); the file name stands alone" % e)
        desc = ""
    if not desc:
        return name
    return "%s (%s)" % (desc, name) if with_name else desc


def _watch_end(run_id, code):
    """Record the loop's end and exit in its pointer, on every way out of the run.
    Likewise best effort: one warning line, the exit unchanged."""
    try:
        watch.finish(run_id, code)
    except Exception as e:
        watch._warn("the run could not be finished (%s)" % e)


def _emit_loop(run_dir, kind, **fields):
    """One of the loop's own progress lines into RUN/events.jsonl -- the same file the
    swarm engine writes, through the same writer: `round_start` (which round, of how many,
    on what seconds budget, and `review` for the --review-round round), `checks_start`
    (the checklist is being run now, `total` items in it), `checks` (what every checklist
    item said after the round), `round_end` (how the round's call came back), `audit_start`
    (the deviation audit is being asked) and `audit_end` (how it came back: `result` is
    "clean", "deviations", "unusable" or "error"). Between-round lines carry counts and
    fixed words only -- never check output. The page reads the loop's state from these
    lines and from nothing else: never a round-*.json, which holds the agent's reply.
    BEST EFFORT like every watch call: a line that cannot be written costs one warning,
    and the loop's own outcome lives in its report, not here."""
    if not run_dir:
        return
    try:
        events.emit(run_dir, kind, **fields)
    except Exception as e:                       # a page never outranks the loop it watches
        watch._warn("the loop's %s event could not be written (%s); the loop goes on"
                    % (kind, e))


def run(o):
    """The until-done loop with the environment hygiene around it.

    _run pops the GIT_* steering variables and sets GIT_OPTIONAL_LOCKS under
    --probe; os.environ must come back exactly as it was found -- set the ones
    that were there, delete the ones that were not. A supervisor used
    in-process (the test suite) that left the optional locks off would change
    every later git call in the process, and could hide a git call that writes
    the user's index. The __main__ interrupt path
    os._exits past this finally; a hard exit leaves whatever the run set, but
    that process' environment dies with it.
    """
    names = probe.GIT_ENV_VARS + ("GIT_OPTIONAL_LOCKS",)
    saved = {n: os.environ[n] for n in names if n in os.environ}
    try:
        return _run(o)
    finally:
        for _steer in names:
            if _steer in saved:
                os.environ[_steer] = saved[_steer]
            else:
                os.environ.pop(_steer, None)


def _run(o):
    if o.advisor:
        # A junk or negative QWEN_ADVISOR_MAX_CALLS is refused here, before the lock, the
        # run's directory and the advisor's: a refused run leaves nothing behind.
        _advisor_budget()
    if o.probe:
        # An inherited GIT_* aims every git call this process and every child makes --
        # probe.make's clone, the sandbox rounds, the checks alike -- at a repository
        # other than the one the arguments name: with GIT_INDEX_FILE=<the user's
        # .git/index> (a pre-commit hook keeps it in the environment), the sandbox's
        # writes would land in the user's index. qwen-agent.sh unsets the same six before
        # exec'ing this; this is the belt for that braces -- a supervisor started
        # directly gets the same hygiene, before the first git call.
        for _steer in probe.GIT_ENV_VARS:
            os.environ.pop(_steer, None)
        # What git calls may still name the USER's repo under --probe are the read-only
        # ones the sandbox build needs: this process's `rev-parse --show-toplevel` and
        # probe.make's diff-index/ls-files. They take no index lock even so: with the
        # optional locks off, git can never touch index.lock beside the user's tree.
        os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        repo = testrun.toplevel(o.repo)
    except RuntimeError as exc:
        print("until-done: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    try:
        with open(o.task, encoding="utf-8") as fh:
            task_text = fh.read()
        task = taskfile.parse(task_text)
    except (OSError, ValueError) as exc:
        print("until-done: task file: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    if "--web" in o.passthrough or os.environ.get("QWEN_WEB") == "1":
        # Every round runs with -q and its stderr is captured, so qwen-agent's own warning
        # never reaches the person who started the run: say it once here.
        print("WARNING: --web with --until-done: the checks can be gamed by fetching upstream "
              "answers (WebFetch is enabled in every round)", file=sys.stderr)
    test_cmd = os.environ.get("QWEN_TEST_CMD", "")
    if any(i.kind == "test" for i in task.items) and not test_cmd.strip():
        print("until-done: the checklist has test checks but QWEN_TEST_CMD is not set", file=sys.stderr)
        return EXIT_USAGE
    # Past the check above, no command means no `test` check: the rounds run --test-no-cmd.
    has_cmd = bool(test_cmd.strip())
    try:
        timeout = int(os.environ.get("QWEN_TEST_TIMEOUT") or testrun.DEFAULT_TIMEOUT)
        _backoff()
    except ValueError:
        print("until-done: QWEN_TEST_TIMEOUT and QWEN_SUPERVISOR_BACKOFF must be integers "
              "(backoff: a comma list)", file=sys.stderr)
        return EXIT_USAGE
    real_state, real_repo = os.path.realpath(state_root()), os.path.realpath(repo)
    if real_state == real_repo or real_state.startswith(real_repo + os.sep):
        print("until-done: the state directory %s is inside the repo; set QWEN_AGENT_STATE elsewhere"
              % real_state, file=sys.stderr)
        return EXIT_USAGE

    sd = repo_state_dir(repo)
    os.makedirs(sd, exist_ok=True)
    lock = os.path.join(sd, "lock")
    # The lock is created INSIDE the try/finally that removes it: with the mkdir
    # before the try, a signal landing between creating the lock and entering
    # the body left the lock held for good -- every later run then exits 14.
    # `mine` keeps a run that found the lock already held from deleting the
    # holder's lock on its way out.
    mine = False
    run_dir = session = None
    run_inbox = None                  # RUN/inbox/, once opened (None: QWEN_STREAM=0,
                                      # or the loop never reached its folder)
    watch_id = None                   # this loop's watch pointer, once registered
    watch_code = None                 # the exit its finish() records (None: not reached)
    asks_on = False                   # asks layout opened AND this loop on the page:
                                      # the only state in which a round may ask (10.3)
    amend_k = 0                       # amendments applied this run (apply_amend counts them)
    amend_applied = []                # report.md's applied rows: (k, local time, full diff)
    amend_rejected = []               # report.md's rejected rows: (local time, enum reason)
    amend_blocks = []                 # coder blocks waiting for the next resumed prompt
    advisor_dir = None                # --advisor: this run's ONE advisor state dir (finally removes it)
    rescue_dir = None                 # --rescue: this run's ONE rescue state dir (finally removes it)
    pending = None                    # the rescue record waiting for the next round's reply
    plan_dir = None                   # --plan: this run's ONE plan dir (finally removes it)
    plan_taken = False                # the plan call's record has been copied to the run dir
    report_path = None                # the report.md of this run, once written (what a
                                      # late cleanup failure adds its note to)
    rounds = tokens = 0
    denied = []
    agent_err = ""
    notes = []
    patch_written = False               # probe.patch is out: the work no longer needs the sandbox
    prev_tools, tool_totals, transcript_found, tools_session = {}, {}, False, None
    results, log, start = [], [], ""
    user_repo, sb = repo, None          # --probe: every round works in sb, never in user_repo

    def finish_probe():
        """Write RUN/probe.patch from the sandbox once; returns its path (None: no sandbox).
        Whatever probe.write_patch raises propagates -- a refused diff leaves patch_written
        False, and that is what keeps the sandbox from being removed."""
        nonlocal patch_written
        if sb is None:
            return None
        path = os.path.join(run_dir, "probe.patch")
        if not patch_written:
            # Written to a fresh temp file and moved into place, never skipped
            # because a file already sits at the target: the session has a shell
            # in the sandbox, and `../../probe.patch` from it IS this path -- a
            # planted file must never be handed back as the run's patch.
            fd, tmp = tempfile.mkstemp(dir=run_dir, prefix="probe.patch.")
            os.close(fd)
            try:
                probe.write_patch(sb, tmp)
                os.replace(tmp, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            patch_written = True
            # The apply hint must paste into a shell as it stands (shlex.quote), as
            # qwen-agent.sh quotes its own -- a state or repo path with a space or a '
            # would break the bare spelling.
            notes.append("probe patch: %s (not applied; to apply: git -C %s apply %s)"
                         % (path, shlex.quote(str(user_repo)), shlex.quote(path)))
            if o.keep_sandbox:
                notes.append("sandbox kept: %s" % sb)
        return path

    def drop_sandbox():
        # The sandbox holds the run's only copy of the work until probe.patch is out of
        # it: never remove it when the patch could not be written. A probe.make that died
        # halfway left no sandbox (sb None) but still left the half-made clone and the
        # marker under run_dir -- and there is nothing to keep there, --keep-sandbox
        # included. A sweep that fails (raises, or refuses) leaves a sandbox behind that
        # nobody chose to keep: return its path so the caller says so -- probe.remove
        # swallows the individual rmdir failures itself, so an exception OR a False
        # answer both mean "something is still there".
        if o.probe and run_dir is not None and (sb is None
                                                or (patch_written and not o.keep_sandbox)):
            try:
                gone = probe.remove(run_dir)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                gone = False
            if not gone:
                return str(sb if sb is not None else run_dir)
        return None

    def advisor_info():
        """(model, state dir) for report.md's advisor section, or None without --advisor.
        Read when the report is written and not after: the finally removes the directory,
        and every path that leaves this run (including the os._exit one) reports first."""
        return (o.advisor, advisor_dir) if advisor_dir is not None else None

    def plan_info():
        """(model, plan dir) for the coder rounds and the report, or None without --plan."""
        return (o.plan, plan_dir) if plan_dir is not None else None

    def take_plan(reply, rnd, rc):
        """Copy the plan call's record into run_dir/claude-calls.jsonl once, with the
        reply of the round it happened in. A record the hook never wrote (it was killed or
        crashed after the call was made) is made up from the counter. Safe to call again."""
        nonlocal plan_taken
        if plan_dir is None or plan_taken:
            return
        recs = _plan_records(plan_dir)
        if recs:
            rec = dict(recs[0])
            rec.setdefault("round", rnd)
        elif _plan_spent(plan_dir):
            why = ("the round timed out inside the plan call" if rc == AGENT_TIMEOUT
                   else "the plan hook left no record (it crashed or exceeded its timeout)")
            rec = {"called": False, "skipped_reason": why, "cost_usd": None, "round": rnd,
                   "advice": None}
        else:
            return
        plan_taken = True
        rec["call"] = "plan"
        rec["reply"] = (reply or "")[:1500] if reply is not None else None
        with open(os.path.join(run_dir, "claude-calls.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        for name in ("plan.md", "plan-digest.md"):        # the full brief and the digest as sent
            with contextlib.suppress(OSError):
                shutil.copyfile(os.path.join(plan_dir, name), os.path.join(run_dir, name))
        if rc == AGENT_TIMEOUT and recs:
            notes.append(PLAN_TIMEOUT_NOTE)
        if rec.get("called") is False:
            notes.append("plan skipped: %s" % rec.get("skipped_reason"))

    def flush_pending():
        """Write the pending rescue record to run_dir/claude-calls.jsonl. The loop
        calls it when the round the record asks about has answered (reply set), and every
        path that writes the report calls it first: a rescue call whose next round never
        ran is still a call this run made, and report.md must say so."""
        nonlocal pending
        take_plan(None, rounds, None)
        if pending is not None:
            with open(os.path.join(run_dir, "claude-calls.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(pending) + "\n")
            pending = None

    def print_amend_line():
        """The line every reporting exit says on stdout once the checklist has been
        amended this run (k > 0): the session that started the loop must learn the
        task changed without opening report.md. apply_amend counts the amendments."""
        if amend_k > 0:
            print("until-done: checklist amended %d time(s); see report" % amend_k)

    def apply_amend(round_no):
        """Spec 10.4: apply the amendment --amend queued under RUN/amend/
        -- the loop calls this at TWO points of every round: right before the
        round prompt is assembled, and immediately before the checks_start emit,
        so a check run always uses the newest task. An amendment that lands
        while a check run is in progress is therefore applied at the NEXT point,
        never to the running one. Only an asks-on loop has the layout to apply
        from; without it this does nothing. An exception inside the apply step
        is treated as the read_error rejection it would have been -- the run
        goes on. A rejection names the enum reason and nothing else: parser
        text and task lines never reach the events."""
        nonlocal amend_k, task_text, task, prev
        if not asks_on:
            return
        try:
            res = asks.apply_pending(run_dir, task_text, amend_k, has_cmd, round_no)
        except Exception:
            # Treated like the rejection it is -- the claim it may have left behind
            # goes where a rejection's bytes go, and the reason rides on the log
            # like _reject_amendment would have put it there.
            res = asks.Rejected("read_error")
            with contextlib.suppress(Exception):
                os.replace(os.path.join(run_dir, asks.AMEND_DIR, asks.APPLYING_FILE),
                           os.path.join(run_dir, asks.AMEND_DIR, asks.REJECTED,
                                        "%d.md" % asks._reject_stamp()))
            asks.log_event(run_dir, "amend_rejected", round=round_no, reason="read_error")
        if res is None:
            return
        if isinstance(res, asks.Rejected):
            print("until-done: amendment rejected (%s)" % res.reason, file=sys.stderr)
            _emit_loop(run_dir, "amend_rejected", round=round_no, reason=res.reason)
            amend_rejected.append((time.strftime("%H:%M:%S"), res.reason))
            return
        amend_k += 1
        task_text, task = res.text, res.task
        with contextlib.suppress(Exception):    # the in-memory text is the run's
            asks.safe_write(os.path.join(run_dir, "task.md"),  # truth now: a task.md
                            task_text.encode("utf-8"))        # that will not land
                                                              # never stops the loop
        prev = None                 # 10.4: the no-progress stop cannot fire across
                                    # an amendment: the old signature is the old task's
        if plan_dir is not None and not plan_taken:
            # --plan: the hook shows the advisor THIS run's task -- until the one
            # plan call is taken, the copy in the plan dir must be the newest one.
            with contextlib.suppress(OSError):
                _write(os.path.join(plan_dir, "task.md"), task_text)
        amend_blocks.append(asks.coder_block(res.k, res.diff))
        amend_applied.append((res.k, time.strftime("%H:%M:%S"), res.diff))
        _emit_loop(run_dir, "amend", k=res.k, round=round_no,
                   added=res.added, removed=res.removed, changed=res.changed)
    try:
        # The handler in _stop_on_signal is not enough on its own: a signal
        # landing between the mkdir and `mine = True` would run the cleanup
        # with mine still False and leave the lock held for good. The stop
        # signals wait in the kernel across that window and are delivered
        # after the assignment, where cleanup knows the lock is ours.
        try:
            mask = _block_stop_signals()
            try:
                os.mkdir(lock)
                mine = True
            finally:
                _unblock_stop_signals(mask)
        except FileExistsError:
            print("until-done: another run holds %s (if no run is active -- a previous one was "
                  "killed with SIGKILL or the machine went down -- remove that directory)" % lock,
                  file=sys.stderr)
            return EXIT_LOCKED
        # A probe run copies the uncommitted state into its sandbox and writes nothing back.
        # Under --probe the status call is skipped entirely, not just its answer: `git
        # status` refreshes stat info and WRITES .git/index back. GIT_OPTIONAL_LOCKS=0
        # does stop that opportunistic refresh -- but the user's tree is read-only for a
        # probe run (the sandbox is meant to carry the dirt), so never calling status is
        # the primary guard and no part of this run may depend on that env var. Same for
        # the start sha: under --probe it is
        # re-read from the sandbox below, so no git call here touches the user's repo
        # (probe.make's own reads are the only ones that may).
        if not o.probe and _git(repo, "status", "--porcelain").strip() and not o.allow_dirty:
            print("until-done: the working tree has uncommitted changes; commit them or pass --allow-dirty",
                  file=sys.stderr)
            return EXIT_DIRTY
        start = "" if o.probe else _git(repo, "rev-parse", "HEAD").strip()
        run_dir = os.path.join(sd, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
        base, k = run_dir, 1
        while os.path.exists(run_dir):
            k += 1
            run_dir = "%s-%d" % (base, k)
        os.makedirs(run_dir)
        # P3: the loop opens its inbox immediately after the folder exists and BEFORE
        # the page registers it -- the registration is the address a note is sent to,
        # and the inbox must already answer when that address goes public.
        run_inbox = _run_inbox_init(run_dir)
        # The ask layout opens with the inbox and before the page registers the
        # folder an answerer is sent to (spec 10.3): asks follow the
        # inbox, so an un-inbox'd loop makes no ask dirs at all.
        asks_ready = _asks_init(run_dir, has_cmd) if run_inbox is not None else False
        # The loop's msg dir (spec 12.2): RUN/msg, the loop as one agent --
        # its seen/ markers and replies persist across rounds (spec 11.2), so an
        # ask answered in round N stays answered after round N+1 starts. It
        # follows the inbox (a QWEN_STREAM=0 loop has neither), and it is never a
        # reason to fail: a folder that cannot be built leaves msg_dir None and
        # the loop runs exactly as before -- no msg env, no relay.
        msg_dir = None
        if run_inbox is not None:
            cand = msgdir.loop_msgdir(run_dir)
            try:
                msgdir.init_msgdir(cand)
                msg_dir = cand
            except (msgdir.MsgError, OSError):
                msg_dir = None
        # The page shows the loop as soon as it has a folder to show: what the task
        # file asks for (its own first description) with its name kept at the end is
        # the title, the folder the progress (the round files under it), and
        # --max-rounds the denominator of that progress.
        watch_id = _watch_start(_watch_title(o.task), run_dir, o.max_rounds)
        # Asks need both halves: an opened layout and a page that names this run
        # (the ask tells the answerer which run id to address).
        asks_on = bool(asks_ready) and watch_id is not None
        # The relay admits this loop's ask_main questions while a round runs
        # (spec 12.3) -- it needs all three: a msg dir to read, an asks layout to
        # write into and a registered id to address. The rounds' msg env carries
        # the same gate: ask_main rides only where the relay does; every messaged
        # round gets the reply tool and its own folder, however (spec 12.7).
        relay_on = msg_dir is not None and bool(asks_ready) and watch_id is not None
        if relay_on:
            _start_relay(run_dir, msg_dir, watch_id)
        msg_env = None
        if msg_dir is not None:
            msg_env = {"QWEN_MSG_DIR": msg_dir,
                       "QWEN_MSG_SELF": watch_id or "loop",
                       "QWEN_MSG_TOOLS": "reply,ask_main" if relay_on else "reply"}
            if relay_on:
                msg_env["QWEN_ASKS_DIR"] = os.path.join(run_dir, asks.ASKS_DIR)
        if o.advisor:
            # ONE state dir for the whole loop, handed to every coder round: the budget
            # and the call log are shared, so QWEN_ADVISOR_MAX_CALLS caps the run rather
            # than each round (a round of its own would restart the count). Made here,
            # before the first round, and removed in the finally below once report.md has
            # read it. Outside the repo and outside run_dir: qwen-test's worktree and the
            # rounds' cwd must not find a cloud-facing tool lying around.
            advisor_dir = tempfile.mkdtemp(prefix="qwen-advisor-run-")
            # The line states the agent's ask budget, 0 (off) included.
            print("until-done: advisor %s via your claude login for every coder round; "
                  "asks: %s" % (o.advisor, _asks_text()),
                  file=sys.stderr)
        if o.rescue:
            # The rescue asks on its OWN state dir and budget, apart from the advisor's
            # (--advisor may be off, and the agent's asks never touch it). Removed in the
            # finally below, like the others.
            rescue_dir = tempfile.mkdtemp(prefix="qwen-rescue-run-")
            if o.max_rounds <= 1:
                print("until-done: rescue %s is unused: --max-rounds 1 leaves no round "
                      "after a failing one" % o.rescue, file=sys.stderr)
            else:
                print("until-done: rescue %s after each failing round via your claude "
                      "login (at most %d calls); the failing output and the diff leave "
                      "this machine" % (o.rescue, o.max_rounds - 1), file=sys.stderr)
        if o.plan:
            # ONE plan dir for the whole loop, like the advisor's: the hook spends the one
            # plan call in whichever round writes first, and every later round finds it
            # spent. The task text goes in for the hook to show the advisor. Outside the repo,
            # run_dir and the sandbox; the finally removes it once report.md has read it.
            plan_dir = tempfile.mkdtemp(prefix="qwen-plan-run-")
            _write(os.path.join(plan_dir, "task.md"), task_text)
            print("until-done: plan %s via your claude login: the first file edit of the run is "
                  "held once for advice (one call)" % o.plan, file=sys.stderr)
        if o.probe:
            # probe.check() and probe.remove() only accept a run folder carrying create()'s
            # marker; this run owns run_dir, so drop it in before the sandbox under it.
            _write(os.path.join(run_dir, probe.RUN_MARKER), probe.RUN_MARKER_WORD + "\n")
            try:
                sb, _ = probe.make(repo, repo, run_dir)
            except Exception as exc:
                # A half-made clone must not outlive the run (drop_sandbox sweeps it:
                # sb is still None), and the failure must leave a report. Write it
                # BEFORE the sweep -- probe.remove empties a run_dir that holds nothing
                # else, and the report would have nowhere to go. There is no sandbox to
                # diff, so the report's git calls run against run_dir: under --probe the
                # user's tree takes no git call of this process at all.
                # (KeyboardInterrupt and SystemExit are BaseExceptions: they keep their
                # own paths -- the interrupted report and 130 below.)
                print("until-done: --probe: %s" % exc, file=sys.stderr)
                flush_pending()
                _close_run_inbox(run_inbox)       # K5: sweep before every report
                unapplied = asks.leftover_pending(run_dir)   # 10.1: housekeeping
                path = _report(run_dir, reason="error: %s: %s" % (type(exc).__name__, exc),
                               code=EXIT_HARNESS, rounds=rounds, session=session,
                               tokens=tokens, results=results, log=log, start=start,
                               repo=run_dir, denied=denied, switches=_switches(o),
                               depth=getattr(o, "depth", None), advisor=advisor_info(), plan=plan_info(), rescue=o.rescue,
                               amendments=(amend_applied, amend_rejected, unapplied))
                report_path = path
                _write_ended(run_dir)             # 10.1: the end marker after the report
                print("report: %s" % path)
                print_amend_line()
                watch_code = EXIT_HARNESS
                return EXIT_HARNESS
            repo = str(sb)
            start = _git(repo, "rev-parse", "HEAD").strip()
        _write(os.path.join(run_dir, "task.md"), task_text)
        log_path = os.path.join(run_dir, "decisions.jsonl")
        t0, prev, garbage, feedback = time.time(), None, 0, None
        reviewed = False                # --review-round: the one review round has been asked for
        review_pending = False          # the next round_start to emit IS that review round
        timeout_run = 0                 # consecutive unusable rounds that were timeouts
        reason, code = "round limit reached", EXIT_PARTIAL
        for rounds in range(1, o.max_rounds + 1):
            # 10.4: the FIRST apply point -- before the prompt is assembled and
            # before the notes are drained, so this round is asked about the
            # newest task.
            apply_amend(rounds)
            resumed = bool(feedback and session)
            prompt = feedback if resumed else FIRST.format(
                task=task_text, log=decisions.render(decisions.load(log_path)),
                shell=SHELL_TEST if has_cmd else SHELL_NONE)
            if amend_blocks:
                # The coder is told what changed (10.4): the pending blocks ride
                # into this RESUMED prompt next to the drained notes, once. A
                # FIRST prompt carries the whole current task already: dropped.
                if resumed:
                    for block in amend_blocks:
                        prompt += "\n\n" + block
                amend_blocks.clear()
            # K5: the drain runs before EVERY round (round 1 included -- notes sent
            # while probe.make ran are pending then) and on every path: FIRST,
            # REVIEW_ROUND, `unusable` feedback alike. Round 1 logs `before_round_1`,
            # later rounds `next_round`.
            prompt += _drain_inbox(run_inbox,
                                   "before_round_1" if rounds == 1 else "next_round",
                                   msg_dir=msg_dir)
            ppath = os.path.join(run_dir, "round-%d.prompt.md" % rounds)
            _write(ppath, prompt)
            sig_before = _tree_sig(repo)
            # The seconds this round's call is spawned with: the loop's own --timeout,
            # grown by the advisor's while the one plan call is still unspent -- the round
            # may sit in the plan hook, and that wait must not eat the round's own.
            round_extra = (_advisor_timeout() if plan_dir is not None
                           and not _plan_spent(plan_dir) else 0)
            round_base = _round_timeout(o.passthrough)
            # The round is being asked NOW: the page counts this round's bar down from this
            # line, over the very budget the call is given. `review` says whether this is
            # the --review-round round, so the page can call it what it is.
            _emit_loop(run_dir, "round_start", round=rounds, max_rounds=o.max_rounds,
                       timeout=(round_base + round_extra) if round_base else None,
                       review=review_pending)
            review_pending = False
            r = call_agent(o.agent, repo, ppath, session, o.passthrough, probe_here=o.probe,
                           test_cmd=has_cmd,
                           # every coder round -- and the review round, which is a round --
                           # asks the same advisor through the same state dir
                           advisor=advisor_info(),
                           # the plan rides with every coder round too (the deviation audit
                           # is called without it); while the one plan call is unspent the
                           # round's timeout grows by the advisor's
                           plan=plan_info(), plan_round=rounds,
                           timeout_extra=round_extra,
                           # the round's tool calls append to the RUN's activity file, so the
                           # page can show the tool this coder is on right now -- and only for
                           # a loop that IS on the page: unregistered, the rounds carry no
                           # activity file and their launcher wires no hook at all
                           activity=(os.path.join(run_dir, watch.ACTIVITY_FILE)
                                     if watch_id else None),
                           # every round is steerable (the driver streams when the
                           # inbox is set); deferral only while a next round can
                           # still follow this one (P2); and every messaged round
                           # carries the loop's msg env -- its qla_msg folder,
                           # name and tools (spec 12.7)
                           inbox=run_inbox, defer=(rounds < o.max_rounds),
                           msg_env=msg_env)
            take_plan(r["result"], rounds, r["rc"])
            if pending is not None:
                # This round is the answer the pending rescue was waiting for:
                # record what it replied (capped -- the log is a summary, not an archive)
                # and the record is complete.
                pending["reply"] = (r.get("result") or "")[:1500]
                flush_pending()
            # A round killed in the middle of an ask leaves the advisor's lock in the
            # state dir. advisor_mcp takes it over at once only when it can tell that the
            # recorded holder is dead; otherwise every later round would sit on it (up
            # to ~660 s with the default timeout) before it could ask. This call_agent has returned, so the round's
            # agent process is gone and no ask can be in flight -- a lock here is dead.
            for d in (advisor_dir, rescue_dir):
                if d is not None:
                    advisor_mcp._unlock(d)
            # The tree as the agent left it, taken once and before any check runs:
            # a `cmd` check runs in the live repo, so one that writes a file would
            # otherwise make a round that changed nothing look like progress.
            sig_round = _tree_sig(repo)
            # The session transcript accumulates, so this round's calls are the
            # difference from the previous round's totals. No readable transcript
            # is empty counts, never a failure.
            # A round that timed out returns no session id; it is still the same session.
            sid = r["session"] or session
            totals = _tool_totals(repo, sid)
            if sid and sid != tools_session:
                # A new session (a resume that came back with a new id) has its own
                # transcript: count it from zero, not against the old session's totals.
                prev_tools, tools_session = {}, sid
            if totals is None:
                per_round = {}
            else:
                transcript_found = True
                per_round = {name: cnt - prev_tools.get(name, 0) for name, cnt in totals.items()
                             if cnt > prev_tools.get(name, 0)}
                prev_tools = totals
                for name, cnt in per_round.items():
                    tool_totals[name] = tool_totals.get(name, 0) + cnt
            r["tools"] = per_round
            _write(os.path.join(run_dir, "round-%d.json" % rounds), json.dumps(r, indent=1))
            denied += r["denied"]
            if r["rc"] in (AGENT_PREFLIGHT, AGENT_APIERR):
                _emit_loop(run_dir, "round_end", round=rounds, rc=r["rc"])
                reason, code = "server error after retries", EXIT_APIERR
                break
            tokens += r["tokens"]
            session = r["session"] or session
            if r["rc"] == AGENT_USAGE:
                # The agent refused to run at all; no retry or round can help.
                _emit_loop(run_dir, "round_end", round=rounds, rc=r["rc"])
                reason, code, agent_err = "agent usage error", EXIT_USAGE, r["stderr"]
                break
            # An empty reply is not a failed round: the model may have edited files and
            # simply ended without text. Done is decided by the checks, so they run
            # either way; the round is "unusable" only if it also changed nothing.
            empty = r["rc"] in (AGENT_EMPTY, AGENT_HARNESS, AGENT_TIMEOUT) or not r["result"].strip()
            unusable = empty and sig_round == sig_before
            if not unusable:
                garbage = 0
                timeout_run = 0
            decisions.append(log_path, decisions.parse(r["result"]), session=session,
                             commit=_git(repo, "rev-parse", "HEAD").strip())
            log = decisions.load(log_path)
            # 10.4: the SECOND apply point -- immediately before the checks: a
            # check run always uses the newest task. An amendment the main
            # session queues while a check run is in progress waits for the
            # next point (this round's prompt-assembly one never reruns; the
            # next round's does) -- it never joins a running check run.
            apply_amend(rounds)
            # The checks are running NOW: the page shows "Testing" from this line until the
            # `checks` line. It carries the checklist's size -- a count and nothing else,
            # never what a check printed. (A runner that dies leaves this line and no
            # `checks`: the round ended, its checks did not report.)
            _emit_loop(run_dir, "checks_start", round=rounds, total=len(task.items))
            try:
                results = checks.run_checks(task.items, repo, test_cmd=test_cmd, timeout=timeout)
            except RuntimeError as exc:
                # no `checks` line for a round whose runner died: there is nothing to say
                _emit_loop(run_dir, "round_end", round=rounds, rc=r["rc"])
                reason, code = "check runner failed: %s" % exc, EXIT_HARNESS
                break
            # What the harness saw after this round, one line per checklist item: the page's
            # checklist and its "N of M checks pass". The item's TEXT is the checklist's own
            # words, trimmed to 100 characters; what a check PRINTED stays in the report.
            _emit_loop(run_dir, "checks", round=rounds,
                       passed=sum(1 for c in results if c.status == "PASS"),
                       failed=sum(1 for c in results if c.status == "FAIL"),
                       unverified=sum(1 for c in results if c.status == "UNVERIFIED"),
                       total=len(results),
                       items=[{"text": c.text[:100], "status": c.status} for c in results])
            # The round is over -- its call came back and its checks ran: the page closes
            # the round's line here (a round the harness lost before its checks says so at
            # the break that ends it instead).
            _emit_loop(run_dir, "round_end", round=rounds, rc=r["rc"])
            failing = [c for c in results if c.status == "FAIL"]
            unlogged = []
            if not failing and not o.no_deviation_audit:
                # The diff is being read against the task NOW: the page shows "Reviewing"
                # from this line until `audit_end`, which every way out of the audit
                # writes -- including the ones that break the run.
                _emit_loop(run_dir, "audit_start", round=rounds)
                unlogged, t, audit_replies, audit_rc, audit_err = deviation_audit(
                    o.agent, repo, run_dir, task_text, log, start, o.passthrough)
                tokens += t
                # One fixed word for how the audit came back -- never its text: a dead or
                # refused call is "error", an unreadable reply twice over is "unusable",
                # found contradictions are "deviations", none at all is "clean".
                _emit_loop(run_dir, "audit_end", round=rounds,
                           result=("error" if audit_rc in (AGENT_USAGE, AGENT_PREFLIGHT,
                                                           AGENT_APIERR, AGENT_HARNESS)
                                   else "unusable" if unlogged is None
                                   else "deviations" if unlogged else "clean"))
                if audit_rc in (AGENT_PREFLIGHT, AGENT_APIERR):
                    # The audit call failed like a coder round would: the server
                    # error ends the run with its own code, not a hand to a human.
                    reason, code = "server error after retries (deviation audit)", EXIT_APIERR
                    break
                if audit_rc == AGENT_USAGE:
                    # The agent refused to run at all; no retry or round can help.
                    reason, code, agent_err = ("agent usage error (deviation audit)",
                                               EXIT_USAGE, audit_err)
                    break
                if unlogged is None:
                    # The coder cannot fix an unreadable audit; hand the diff to a human.
                    why = ("timed out" if audit_rc == AGENT_TIMEOUT
                           else "failed (agent exit %d)" % audit_rc if audit_rc
                           else "unusable")
                    reason, code = ("checks pass; deviation audit %s "
                                    "\u2014 review the diff manually" % why), EXIT_PARTIAL
                    if audit_rc and audit_err.strip():
                        # Why the call failed is in the launcher's LAST lines (its
                        # banner comes first); the report keeps those.
                        agent_err = "\n".join(audit_err.strip().splitlines()[-20:])
                    notes += ["audit reply (unusable): %s" % p for p in audit_replies]
                    break
            now = frozenset(["item%d" % c.index for c in failing] + ["dev:%s" % u for u in unlogged])
            if not now:
                if o.review_round and not reviewed:
                    if session:
                        reviewed = True
                        spent = ((o.budget_tokens and tokens >= o.budget_tokens) or
                                 (o.budget_seconds and time.time() - t0 >= o.budget_seconds))
                        if rounds < o.max_rounds and not spent:
                            # One more round in the same session; the checks (and the audit)
                            # run again after it, and it counts toward --max-rounds.
                            # The next round_start carries this as its review flag.
                            review_pending = True
                            notes.append("review round: round %d" % (rounds + 1))
                            prev, feedback = None, REVIEW_ROUND.format(
                                check_it=CHECK_TEST if has_cmd else CHECK_NONE)
                            continue
                        notes.append("review round skipped: the checks passed with no round or "
                                     "budget left for it")
                    else:
                        # Nothing to resume: say so instead of letting "done" read as reviewed.
                        notes.append("review round skipped: no session id")
                reason, code = "done", EXIT_OK
                break
            if unusable:
                garbage += 1
                timeout_run = timeout_run + 1 if r["rc"] == AGENT_TIMEOUT else 0
                if garbage >= 2:
                    reason, code = ("two rounds timed out with no change" if timeout_run >= 2
                                    else "two unusable replies in a row"), EXIT_HARNESS
                    break
                feedback = ("Your last round ran out of time. Continue where you left off."
                            if r["rc"] == AGENT_TIMEOUT else
                            "Your last reply was empty or unusable. Continue the task.")
                continue
            # Progress = a different failing set OR a tree the AGENT changed. A model
            # still editing toward one stubborn item is working, not stuck. `stalled`
            # is what a writing check forces: its file sits in this round's starting
            # tree, so consecutive signatures differ while the agent does nothing.
            sig = (now, sig_round)
            stalled = prev is not None and now == prev[0] and sig_round == sig_before
            if sig == prev or stalled:
                reason, code = ("no progress: the same checks failed two rounds in a row "
                                "and the agent changed nothing"), EXIT_NOPROGRESS
                break
            prev = sig
            if (o.budget_tokens and tokens >= o.budget_tokens) or \
               (o.budget_seconds and time.time() - t0 >= o.budget_seconds):
                reason, code = "budget exhausted", EXIT_PARTIAL
                break
            feedback = NOT_DONE.format(
                fails=_fails_text(failing),
                unlogged=("Spec deviations with no DEVIATION entry:\n"
                          + "\n".join("  %s" % u for u in unlogged) + "\n") if unlogged else "")
            if r["denied"]:
                # Repeat the fence where the model will read it: the denials it
                # just hit were attempts at commands that can never run. This
                # round's count only -- the running total would be noise. A round
                # that ran without a test command has no shell at all, and must not
                # be pointed at a qwen-test it was never given.
                fence = ("Only qwen-test runs; use Read, Grep and Glob for files."
                         if has_cmd else
                         "No shell is available this run; use Read, Grep and Glob.")
                feedback += ("\n%d Bash calls were denied last round. %s"
                             % (len(r["denied"]), fence))
            # Spec 10.3: a failing round of a loop the main session is listening to
            # (page on, layout open, lease live) writes an ask instead of making the
            # rescue call, and does not wait for an answer. Computed BEFORE the
            # rescue branch: it is what the branch below records its skip with.
            ask_ok = (asks_on and failing and rounds < o.max_rounds
                      and asks.lease_live(run_dir))
            ask_written = False
            if ask_ok:
                # The ask is the loop's only side of the conversation: the layout's
                # own refusals (a symlinked asks/, a blocked write) are never the
                # round's problem, and a written ask alone earns the log event --
                # and alone stands the rescue down (a failed write keeps today's rescue).
                with contextlib.suppress(Exception):
                    asks.write_ask(run_dir, rounds, asks.ask_text(
                        n=rounds, max_rounds=o.max_rounds,
                        title=_watch_title(o.task, with_name=False), run_id=watch_id, repo=repo,
                        probe=bool(o.probe),
                        task_path=os.path.join(run_dir, "task.md"),
                        next_started=time.strftime("%H:%M:%S"), start=start,
                        diffstat=_diffstat(repo, start), fails=_fails_text(failing)))
                    asks.log_event(run_dir, "written", round=rounds)
                    ask_written = True
            if rescue_dir is not None and rounds < o.max_rounds:
                # The last round follows this prompt, so ask Claude about its
                # failure now: the advice rides into the next prompt, and the record
                # waits for that round's reply (flushed above, or by flush_pending when
                # the loop ends). A skipped call leaves the plain NOT_DONE prompt.
                if not failing:
                    # The round is "failing" only because of unlogged deviations: the
                    # checks themselves all passed, so there is no failing output the
                    # advisor could be told about. Record the skip like any other.
                    why = "no failing checks (unlogged deviations only)"
                    pending = {"call": "rescue", "called": False, "skipped_reason": why,
                               "cost_usd": None,
                               "round": rounds, "advice": None, "reply": None}
                    notes.append("rescue after round %d skipped: %s" % (rounds, why))
                elif ask_written:
                    # The main session is listening: the rescue stands down in
                    # favour of the ask just written, and says so like any skip.
                    pending = {"call": "rescue", "called": False,
                               "skipped_reason": "main session listening",
                               "cost_usd": None,
                               "round": rounds, "advice": None, "reply": None}
                    notes.append("rescue after round %d skipped: main session listening"
                                 % rounds)
                else:
                    advice, info = rescue_advice(
                        o.rescue, rescue_dir,
                        max(1, o.max_rounds - 1),
                        os.path.join(run_dir, "rescue.md"), repo, start,
                        _fails_text(failing), task_text,
                        check_files=_check_files(task.items, failing, repo))
                    pending = dict(info, call="rescue", round=rounds, advice=advice, reply=None)
                    if advice:
                        feedback += ADVICE_BLOCK.format(advice=advice)
                    else:
                        notes.append("rescue after round %d skipped: %s"
                                     % (rounds, info["skipped_reason"]))
        patch = finish_probe()
        flush_pending()
        _close_run_inbox(run_inbox)               # K5: sweep before every report
        unapplied = asks.leftover_pending(run_dir)   # 10.1: an amendment nobody
                                                     # reached moves aside before the
                                                     # report reads (10.4: it is
                                                     # listed as unapplied there)
        path = _report(run_dir, reason=reason, code=code, rounds=rounds, session=session,
                       tokens=tokens, results=results, log=log, start=start, repo=repo,
                       denied=denied, agent_err=agent_err, notes=notes,
                       tools=tool_totals, transcript_found=transcript_found,
                       switches=_switches(o), depth=getattr(o, "depth", None),
                       advisor=advisor_info(), plan=plan_info(), rescue=o.rescue,
                       amendments=(amend_applied, amend_rejected, unapplied))
        report_path = path
        _write_ended(run_dir)                     # 10.1: the end marker after the report
        print("until-done: %s after %d round(s); session %s" % (reason, rounds, session or "-"))
        if patch:
            print("patch: %s" % patch)
        if sb is not None and o.keep_sandbox:
            print("sandbox kept: %s" % sb)     # as --keep-sandbox's help promises
        print("report: %s" % path)
        print_amend_line()
        watch_code = code
        return code
    except KeyboardInterrupt:
        watch_code = EXIT_INTERRUPTED
        patch = None
        if run_dir:
            with contextlib.suppress(Exception):
                # an interrupted probe run still hands back its work; ANY failure here
                # (a refused diff included) leaves patch_written False, so the sandbox
                # is kept below rather than removed with the work still only in it
                patch = finish_probe()
            if patch is None and sb is not None:
                print("sandbox kept: %s" % sb, file=sys.stderr)
                # The stderr line dies with a closed terminal; the report is what
                # the reader finds, and it must name the kept sandbox too.
                notes.append("sandbox kept: %s" % sb)
            flush_pending()
            _close_run_inbox(run_inbox)           # K5: sweep before every report
            unapplied = asks.leftover_pending(run_dir)   # 10.1: housekeeping
            path = _report(run_dir, reason="interrupted", code=EXIT_INTERRUPTED, rounds=rounds,
                           session=session, tokens=tokens, results=results, log=log, start=start,
                           repo=run_dir if (o.probe and sb is None) else repo,
                           denied=denied, notes=notes,
                           tools=tool_totals, transcript_found=transcript_found,
                           switches=_switches(o), depth=getattr(o, "depth", None),
                           advisor=advisor_info(), plan=plan_info(), rescue=o.rescue,
                           amendments=(amend_applied, amend_rejected, unapplied))
            report_path = path
            _write_ended(run_dir)                 # 10.1: the end marker after the report
            # A dead terminal (the window closed under the run) must not turn
            # the interrupt into exit 1: an OSError escaping this handler would
            # skip the 130 below, so every print here swallows it.
            with contextlib.suppress(OSError):
                if patch:
                    print("patch: %s" % patch)
                    if o.keep_sandbox and sb is not None:
                        print("sandbox kept: %s" % sb)     # as --keep-sandbox's help promises
                print("report: %s" % path)
                print_amend_line()
        with contextlib.suppress(OSError):
            if session:
                print('until-done: interrupted; continue by hand with: qwen-agent --resume %s "<prompt>"'
                      % session, file=sys.stderr)
            else:
                print("until-done: interrupted before any session started", file=sys.stderr)
        # A dead terminal survived the prints above, but CPython gets one
        # more chance at shutdown: flushing the dead stream there fails
        # again and the interpreter exits 120, contradicting the report's
        # 130. Flush what can still be flushed, then leave without any
        # shutdown at all. os._exit skips the finally below, so the lock
        # goes first; in-process callers must keep their interpreter, so
        # they still get the plain return.
        with contextlib.suppress(OSError):
            sys.stdout.flush()
            sys.stderr.flush()
        if __name__ == "__main__":
            # os._exit skips the finally below, so the sweep and its leftover
            # report happen here. The note goes in before the print: a dead
            # terminal takes the print, not the report. The watch pointer is
            # finished here for the same reason: nothing else would.
            _watch_end(watch_id, EXIT_INTERRUPTED)
            with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
                leftover = drop_sandbox()
                if leftover is not None:
                    _add_note(report_path, "sandbox not removed: %s" % leftover)
                    print("sandbox not removed: %s" % leftover, file=sys.stderr)
            if mine:
                shutil.rmtree(lock, ignore_errors=True)
            # The advisor's counter, lock and call log are this run's alone: whatever
            # exits, they go with it (the same sweep the finally below makes).
            for d in (advisor_dir, rescue_dir, plan_dir):
                if d is not None:
                    shutil.rmtree(d, ignore_errors=True)
            # os._exit skips the finally, so the inbox sweep happens here too (K5),
            # and with it the end marker (10.1): both idempotent with what the
            # interrupted report above already did.
            _close_run_inbox(run_inbox)
            _write_ended(run_dir)
            os._exit(EXIT_INTERRUPTED)
        return EXIT_INTERRUPTED
    except Exception as exc:
        watch_code = EXIT_HARNESS               # a crash is exit 8, reported or re-raised
        # Without --probe the work sits in the user's tree and survives a crash; under
        # --probe the sandbox is its only copy, so an error must not throw it away: try
        # the patch first, and when it cannot be written (a refused diff, a dead agent
        # that deleted the .base) KEEP the sandbox and say so on stderr. Then report and
        # exit 8 -- no traceback either way.
        if not o.probe or run_dir is None:
            raise
        patch = None
        with contextlib.suppress(Exception):
            patch = finish_probe()        # may raise again: the same refused diff
        if patch is None and sb is not None:
            print("sandbox kept: %s" % sb, file=sys.stderr)
            # Name the kept sandbox in the report too: it holds the run's work.
            notes.append("sandbox kept: %s" % sb)
        with contextlib.suppress(OSError):
            # The pending record is worth writing on the way out, but a record whose
            # write fails must not mask the error this report is about -- and must
            # not take the report (and the 8) down with it.
            flush_pending()
        _close_run_inbox(run_inbox)               # K5: sweep before every report
        unapplied = asks.leftover_pending(run_dir)   # 10.1: housekeeping before the report
        path = _report(run_dir, reason="error: %s: %s" % (type(exc).__name__, exc),
                       code=EXIT_HARNESS, rounds=rounds, session=session, tokens=tokens,
                       results=results, log=log, start=start,
                       repo=repo if sb is not None else run_dir,
                       denied=denied, agent_err=agent_err, notes=notes,
                       tools=tool_totals, transcript_found=transcript_found,
                       switches=_switches(o), depth=getattr(o, "depth", None),
                       advisor=advisor_info(), plan=plan_info(), rescue=o.rescue,
                       amendments=(amend_applied, amend_rejected, unapplied))
        report_path = path
        _write_ended(run_dir)                     # 10.1: the end marker after the report
        with contextlib.suppress(OSError):
            if patch:
                print("patch: %s" % patch)
            print("report: %s" % path)
            print_amend_line()
        return EXIT_HARNESS
    finally:
        # K5: the sweep also happens here, so the exception path that re-raises
        # without reporting still closes its inbox (idempotent with the sweeps that
        # ran before every report). The end marker rides with it (10.1): every way
        # out of the loop stamps RUN/asks/.ended, this one included.
        _close_run_inbox(run_inbox)
        _write_ended(run_dir)
        # A sandbox sweep that raises must not skip the lock removal: the next run
        # would be locked out (exit 14) by a run that already ended. A sweep that
        # cannot finish leaves a sandbox nobody chose to keep: say so -- stderr and
        # the report, with the exit code unchanged (this is a leftover, not a failure
        # of the run itself).
        with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
            leftover = drop_sandbox()
            if leftover is not None:
                _add_note(report_path, "sandbox not removed: %s" % leftover)
                print("sandbox not removed: %s" % leftover, file=sys.stderr)
        if mine:
            shutil.rmtree(lock, ignore_errors=True)
        # The advisor state dir outlives the loop only until report.md has read it: no
        # exit path (limit, done, interrupt, crash) leaves a run's counter and call log
        # behind, and every one of them reports before it gets here.
        _keep_call_logs(run_dir, advisor=advisor_dir, plan=plan_dir, rescue=rescue_dir)
        for d in (advisor_dir, rescue_dir):
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)
        if plan_dir is not None:
            _keep_gate_records(plan_dir, run_dir)
            shutil.rmtree(plan_dir, ignore_errors=True)
        # Every way out of the run closes its watch pointer (the interrupted os._exit
        # above finishes before it leaves, since it skips this finally): limit, done,
        # interrupt, crash and the exits that never registered -- finish() takes a None
        # id quietly. Best effort: the exit code this returns is already decided.
        _watch_end(watch_id, watch_code)


def _stop_on_signal(signum, frame):
    """Route SIGINT/SIGHUP/SIGTERM through the Ctrl-C path (KeyboardInterrupt).

    The agent runs in its own session, so it never sees the terminal's hangup:
    dying here without stopping it would leave it running -- orphaned, worktree
    held, repo lock held. Raising KeyboardInterrupt makes _run_agent call
    _stop_agent, run() write the partial report, and the finally release the
    lock, exiting 130 like any other interrupt.

    Once the interrupt path has started, further signals are ignored first:
    a second one landing on the cleanup path raises where no handler is
    prepared -- the report half-written, the lock half-removed, the exit code
    no longer 130. Ignoring lets the cleanup finish and still exits 130.
    """
    for _sig in (getattr(signal, n, None) for n in ("SIGTERM", "SIGHUP", "SIGINT")):
        if _sig is not None:
            with contextlib.suppress(ValueError):
                signal.signal(_sig, signal.SIG_IGN)
    raise KeyboardInterrupt


def _block_stop_signals():
    """Park SIGINT/SIGTERM/SIGHUP in the kernel; return the mask to restore.

    Handlers cannot protect a window as short as "mkdir the lock, mark it
    ours": the interrupt they raise may land on either side of the
    assignment. Blocked signals cannot be raised at all; the kernel holds
    them until _unblock_stop_signals, by which point the lock is ours and
    the cleanup path is complete. POSIX only -- where pthread_sigmask is
    missing (Windows) this is a no-op and the window stays as it was.
    """
    if not hasattr(signal, "pthread_sigmask"):
        return None
    sigs = {s for s in (getattr(signal, n, None) for n in ("SIGINT", "SIGTERM", "SIGHUP"))
            if s is not None}
    return signal.pthread_sigmask(signal.SIG_BLOCK, sigs)


def _unblock_stop_signals(mask):
    if mask is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # The platform may have none, some or all; install whatever exists. SIGINT
    # goes through the same handler so the first Ctrl-C also disarms the rest.
    # (Not the main thread -- e.g. an embedding caller -- simply keeps default
    # dispositions rather than failing the run.)
    for _sig in (getattr(signal, n, None) for n in ("SIGTERM", "SIGHUP", "SIGINT")):
        if _sig is not None:
            with contextlib.suppress(ValueError):
                signal.signal(_sig, _stop_on_signal)
    passthrough = []
    if "--" in argv:
        i = argv.index("--")
        argv, passthrough = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="qwen-agent --until-done")
    ap.add_argument("--task", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--agent", action="append", required=True)
    ap.add_argument("--max-rounds", type=int, default=8)
    ap.add_argument("--budget-tokens", type=int, default=0)
    ap.add_argument("--budget-seconds", type=int, default=0)
    ap.add_argument("--allow-dirty", action="store_true")
    ap.add_argument("--no-deviation-audit", action="store_true")
    ap.add_argument("--review-round", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--keep-sandbox", action="store_true")
    # The depth mode the shell computed for this loop (report.md records it). The
    # shell decomposes depth ONCE: every agent call this runs gets a typed
    # --shallow and QWEN_DEPTH=shallow (see _run_agent), so a round never implies
    # a depth switch of its own.
    ap.add_argument("--depth", choices=("default", "deep", "shallow"), default=None)
    # The advisor model, typed by the caller and given to THIS loop: the loop makes one
    # state dir and hands it to every coder round, so one budget covers the run. It is
    # not part of the passthrough (that would put it in the deviation audit's call too).
    ap.add_argument("--advisor", default=None)
    # --rescue: the model the supervisor itself asks after a failing round that another
    # round follows. Independent of --advisor: its own state dir and budget.
    ap.add_argument("--rescue", default=None)
    # --plan: the model that advises once, when the run first writes a file. Like --advisor
    # it is the loop's own option, never part of the passthrough (the audit would get it).
    ap.add_argument("--plan", default=None)
    try:
        o = ap.parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    o.passthrough = passthrough
    return run(o)


if __name__ == "__main__":
    sys.exit(main())
