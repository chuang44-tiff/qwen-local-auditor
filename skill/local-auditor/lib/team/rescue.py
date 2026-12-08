"""The optional Claude rescue of a stuck part (spec 5.6). Pure helpers plus one call.

With --rescue MODEL, a part whose debug episodes are spent and that is still stuck gets
ONE Claude call: guidance for the coder's next prompt, or a single line `RECUT: <why>`
that stops the part. The call is advisor_mcp.ask with a team-specific question, never
the supervisor's. Everything sent is scrubbed of Qwen's thinking: the failing output,
both debugger diagnoses and the diff stat. The Claude process is tracked in a ProcList
so an interrupt kills it."""
from __future__ import annotations

import os
import re
import threading

from lib import advisor_mcp
from lib.team import finish, sync

MAX_GUIDANCE = 4000
_OUTPUT_SHARE = 6000
_DIAG_SHARE = 1500
# <think>, <thinking> or <reasoning> spans; the unclosed opener runs to the end
_SPAN = re.compile(r"<(think|thinking|reasoning)>.*?</\1>", re.S | re.I)
_OPEN = re.compile(r"<(think|thinking|reasoning)>", re.I)
_CLOSE = re.compile(r"</(think|thinking|reasoning)>", re.I)


def clean(text) -> str:
    """Model-written text with every reasoning block out. A closing tag with no opener
    (a template that opens the block itself) takes everything before it too."""
    text = finish.scrub(text or "")
    text = _SPAN.sub("", text)
    m = _OPEN.search(text)
    if m:
        text = text[:m.start()]
    last = None
    for last in _CLOSE.finditer(text):
        pass
    if last:
        text = text[last.end():]
    return text.strip()


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "[...cut...]\n" + text[-limit:]


def safe_stat(stat: str) -> str:
    """A diff stat without the lines of secret-looking paths."""
    keep = []
    for line in (stat or "").splitlines():
        path = line.split("|")[0].strip() if "|" in line else ""
        if path and advisor_mcp.looks_secret(path):
            continue
        keep.append(line)
    return "\n".join(keep)


def question(plan, part, failing_ids, output, diagnoses, diff_stat) -> tuple:
    """(question, context), every field scrubbed. The question asks for guidance for
    the coder, or the single line `RECUT: <why>`. The context stays under the advisor's
    12000-character limit."""
    q = ("A coding agent owns part '%s' of a team plan and has been stuck on the same "
         "failing checks through every debugging attempt. Reply with ONE of:\n"
         "(a) concrete guidance for the coder's next attempt: what is actually wrong and "
         "what to change, as a short numbered list; or\n"
         "(b) if the part cannot be finished as cut (its checks contradict its "
         "description, or it needs files another part owns), a single line "
         "`RECUT: <why>` and nothing else." % part.id)
    lines = ["Goal: %s" % clean(plan.goal),
             "Part: %s" % clean(part.description or "(no description)"),
             "The part owns: %s" % ", ".join(part.owns),
             "Its checks:"]
    for c in part.checks:
        lines.append("- %s: %s" % (c.id, clean(c.text)))
    lines.append("Failing check ids: %s" % ", ".join(sorted(failing_ids)))
    head = "\n".join(lines)
    diags = [clean(d) for d in (diagnoses or ())]
    diags = [_tail(d, _DIAG_SHARE) for d in diags if d]
    parts = [head]
    for i, d in enumerate(diags[-4:], 1):
        parts.append("Diagnosis %d:\n%s" % (i, d))
    stat = safe_stat(clean(diff_stat))
    if stat:
        parts.append("The part's diff stat:\n%s" % stat)
    tail = "Failing output:\n%s" % _tail(clean(output), _OUTPUT_SHARE)
    ctx = "\n\n".join(parts + [tail])
    if len(ctx) > advisor_mcp.MAX_CONTEXT:
        ctx = ctx[:advisor_mcp.MAX_CONTEXT - 20] + "\n[...cut...]"
    return q, ctx


def parse(answer: str) -> tuple:
    """("recut", why) when a line starts `RECUT:`, else ("guidance", text). The
    `ADVICE (...)` header line and a trailing `Not attached:` note are dropped."""
    lines = (answer or "").splitlines()
    if lines and lines[0].startswith("ADVICE ("):
        lines = lines[1:]
    body = []
    for ln in lines:
        if ln.startswith("Not attached:"):
            break
        body.append(ln)
    for ln in body:
        s = ln.strip()
        if s.startswith("RECUT:"):
            return "recut", clean(s[len("RECUT:"):]) or "no reason given"
    return "guidance", clean("\n".join(body))[:MAX_GUIDANCE].strip()


class ProcList:
    """The live Claude processes of the run. close() kills what is live, and a process
    appended after that is killed on arrival, so an interrupt that lands between the
    check and the spawn still ends the call."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = []
        self._closed = False

    def append(self, p):
        with self._lock:
            self._procs.append(p)
            closed = self._closed
        if closed:
            _kill(p)

    def remove(self, p):
        with self._lock:
            if p in self._procs:
                self._procs.remove(p)

    def close(self):
        with self._lock:
            self._closed = True
            live = list(self._procs)
        for p in live:
            _kill(p)


def _kill(p):
    try:
        if os.name == "posix":
            import signal
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (OSError, ProcessLookupError):
        try:
            p.kill()
        except OSError:
            pass


def diff_stat(run, pid) -> str:
    """Per owned file: path | +added -removed, from the part's own diff against its
    base (secret paths dropped by safe_stat). "" when the diff cannot be read."""
    st = run.parts[pid]
    try:
        diff = sync.owned_diff(run.git, st.clone, st.base, st.last_tree, run.plan, pid)
    except Exception:
        return ""
    rows, cur = [], None
    for ln in diff.splitlines():
        if ln.startswith("diff --git "):
            cur = [ln.rsplit(" b/", 1)[-1], 0, 0]
            rows.append(cur)
        elif cur and ln.startswith("+") and not ln.startswith("+++"):
            cur[1] += 1
        elif cur and ln.startswith("-") and not ln.startswith("---"):
            cur[2] += 1
    return "\n".join(" %s | +%d -%d" % tuple(r) for r in rows)


def _tools_on(env) -> bool:
    """claude_tools_for in qwen-agent.sh: read tools unless QWEN_CLAUDE_TOOLS=0 or the
    scope list QWEN_ADVISOR_TOOLS leaves rescue out."""
    if env.get("QWEN_CLAUDE_TOOLS") == "0":
        return False
    scopes = [x.strip() for x in (env.get("QWEN_ADVISOR_TOOLS") or "").split(",")]
    scopes = [x for x in scopes if x]
    return not scopes or any(x in ("1", "rescue", "fail") for x in scopes)


def call_env(run) -> dict:
    env = dict(os.environ)
    state = os.path.join(run.root, "rescue-state")
    os.makedirs(state, exist_ok=True)
    env["QA_ADVISOR_STATE"] = state
    env["QA_ADVISOR_MODEL"] = run.knobs.rescue
    env["QA_ADVISOR_MAX_CALLS"] = str(run.knobs.rescue_cap or len(run.parts) or 1)
    env["QA_CLAUDE_CALL"] = "rescue"
    env["QA_ADVISOR_LOG"] = os.path.join(run.root, "rescue-log.md")
    claude = (env.get("QA_ADVISOR_CLAUDE") or env.get("QWEN_ADVISOR_CLAUDE")
              or env.get("QWEN_CLAUDE_BIN"))
    if claude:
        env["QA_ADVISOR_CLAUDE"] = claude
    if env.get("QWEN_ADVISOR_TIMEOUT"):
        env["QA_ADVISOR_TIMEOUT"] = env["QWEN_ADVISOR_TIMEOUT"]
    env.pop("QA_ADVISOR_TOOLS", None)
    if _tools_on(env):
        env["QA_ADVISOR_TOOLS"] = "1"
    return env


def call(run, pid) -> tuple:
    """("guidance", text) or ("recut", why). Any failure (Claude missing, a timeout, a
    spent budget, a refusal, the run stopping) is ("guidance", ""), and the part stops
    as it would without a rescue. Never raises."""
    st = run.parts[pid]
    part = run._part(pid)
    try:
        with run._lock:
            dbg = [d for r in run.debug_runs if r["part"] == pid
                   for _angle, d in r["diagnoses"]]
        diagnoses = dbg[-2:] + list(st.diagnoses)[-2:]      # both debuggers, then the judge
        q, ctx = question(run.plan, part, st.failing, st.last_output, diagnoses,
                          diff_stat(run, pid))
        if run.stop_reason:
            return "guidance", ""
        answer = advisor_mcp.ask(q, ctx, None, call_env(run), st.clone,
                                 procs=run._claude_procs)
    except Exception:                    # Refused, Unavailable or anything else: no guidance
        return "guidance", ""
    return parse(answer)
