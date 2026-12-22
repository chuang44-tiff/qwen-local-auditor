# Instant Ask and Steer now: talking to a running agent without waiting

Status: design, approved approaches (1A + 2A); spikes passed 2026-12-21.

## Why

Talking to a running qwen agent today waits on whatever it is doing. `qwen-agent --ask`
and the watch page's Ask drop a note into the run's inbox; the stream driver writes it
to claude's stdin at once, but Claude Code only reads it at the agent's next model call,
i.e. after the current tool call returns (a test suite, a long Bash command, a
subagent), and then only answers if the agent chooses to call its `reply` tool. The
asker waits up to 600 s for something that may never come. Steering (`--send`) has the
same delay: a correction lands after the work it was meant to stop.

The owner wants two things, both usable from the watch page AND from the main Claude
session (CLI):

1. **Ask: an answer right away**, like `/btw` in Claude Code: a side lane answers from
   what the agent has seen so far, and the agent is never disturbed and never sees it.
2. **Steer now: change the agent's behaviour right away**: the agent's current tool call
   or reply is stopped and the message is its next input.

Success: an Ask answered in seconds while the agent sits in a long tool call; a Steer now
acted on within seconds; neither can happen by accident.

## Goals

- `qwen-agent --ask ADDRESS TEXT` (and the page's Ask) answered by a side lane in
  seconds, through the same reply plumbing as today, so `--answer`, the exits (0/10/11/3/2)
  and the page thread keep working unchanged.
- `qwen-agent --send --now ADDRESS TEXT` (and the page's Steer now) interrupts the agent
  and delivers the text as its next message.
- Watch page composer: one Send button with a mode dropdown -- **Ask** (default),
  **Note**, **Steer now** -- that resets to Ask after every successful send; Steer now changes the
  button to "Stop & steer" in a warning colour.
- Works for every run the stream driver drives: single-shot agents, until-done rounds,
  swarm/research units, team agents (anything with an inbox).

## Non-goals

- The other direction (an agent's `ask_main` question reaching the main Claude session at
  once). Owner chose not to build this now; `--next-ask` in the background stays the way.
- Changing `--send` without `--now`, `ask_main`, `share`, or harness notes.
- Runs with no inbox (`QWEN_STREAM=0`, `-w` without a page, `--interactive`): Ask and
  Steer now report "unavailable" (exit 3) there, as Ask does today.

## Anti-goals (a failure even if it "works")

- An Ask that disturbs the agent: any line on its stdin, any change to its transcript,
  or a slowed tool call beyond the shared server's normal batching.
- A Steer now that happens by accident: by default mode, by a sticky dropdown, by a
  harness/share note, or by a page viewer without the send key.
- A side lane that can act: it gets no tools, no MCP servers, no write access.
- Fork sessions showing up as real sessions (history builders, `--resume` lists, team
  transcripts, the advisor/plan budgets).
- A lost Ask: if the side lane cannot answer, the asker is told, not left waiting.

## Constraints and facts (from the spikes and the code)

- **Spike 1 (interrupt), this machine, claude.exe of 2026-12-21:** writing
  `{"type":"control_request","request_id":ID,"request":{"subtype":"interrupt"}}` on a
  stream-json stdin while the agent ran `sleep 120` in Bash gave an immediate
  `control_response` (`subtype: success`), a `result` with
  `subtype: error_during_execution, is_error: true`, and killed the tool's process tree
  (no `sleep 120` survived, on Windows). The process and session stayed alive: a user
  line sent right after was answered in 0.6 s in the same session.
- **Spike 2 (fork):** while the agent ran `sleep 60`,
  `claude -p --resume SID --fork-session --tools "" --output-format json -- QUESTION`
  (same model/env) answered correctly in 4.4 s from the session so far (it knew a word
  the agent had written and the command it was waiting on). The original was undisturbed
  and finished normally; the fork got its own session id. The fork called the in-flight
  call "interrupted" -- it sees a tool_use without a result -- so the side prompt must
  say the call is still running in the main agent.
- **Spike 3 (persistence, cache), the ~31k-token audit replay session:**
  `--resume SID --fork-session --no-session-persistence` works together -- four forks,
  session-file count 2 before and 2 after. The fork's prefix does NOT match the agent's
  (different tool list): the first fork read 31k tokens fresh and answered in 4.1 s; a
  second fork of the same shape hit the server's cache (34k cached, 5 fresh) and answered
  in 1.5 s. Keeping the agent's tool list did not help (4.1 s / 1.3 s). So: the first Ask
  of a run pays one full prefill of the session (about 8k tokens/s on this server, i.e.
  ~25 s for a 200k-token session), later Asks of the same run are fast.
- **How claude 2.1.354 handles what waits (whole-branch review, 2026-12-22, real
  claude.exe against a scripted API):** a turn can be interrupted from its `system/init`
  on; the message that opened it is echoed (`isReplay`) with the first assistant block, or
  before the cut, and stays in the session. The moment a turn ends or is cut, claude opens
  the next one from every line it has not read yet, joined with newlines into ONE message
  with ONE echo. Lines that waited for a tool call are echoed one by one when it returns.
  An interrupt between turns is acknowledged and does nothing. No hook fires for a tool
  call that an interrupt cut.
- The local server is vLLM: concurrent requests are batched.
- Today's plumbing: `notes.queue_main_note(address, text, kind="note"|"ask", via=...)`
  is the one door for main notes (CLI `cmd_send`/`cmd_ask`, page `watch_msg.send`);
  the answer to an ask is published with `msgdir.publish_reply(M, note_id, text)` and
  read by `msgdir.read_reply` (`--ask`'s wait, `--answer`, the page's `pollAsk`).
  `lib/stream_driver.py` polls the inbox, writes notes as stream-json user lines, and
  knows the session id (from `system/init`) and claude's argv.
- `queue_main_note` lets a plain main note double as the answer to the agent's oldest
  open `ask_main` question (the answer marker). An Ask answered by the side lane never
  reaches the agent, so it must NOT take that marker.

## Approaches considered

**Ask (side answer)**

- **1A, chosen: fork the live session.** The driver runs a short-lived
  `claude -p --resume SID --fork-session --no-session-persistence --tools ""` with the
  question. Claude Code reads its own transcript (tool blocks, compaction, half-finished
  calls), the system prompt matches so the server's prefix cache hits. Cost: a claude
  start (~2-4 s) per Ask.
- 1B, rejected: rebuild the conversation from the transcript JSONL in Python and call
  vLLM directly. Faster, but re-implements Claude Code's transcript format and breaks
  on its updates.

**Steer now**

- **2A, chosen: urgent note = interrupt, then deliver.** The driver sends Claude Code's
  interrupt control request (what Esc does), waits for the acknowledgement, then writes
  the note. Cost: the interrupted tool call is cut off (edits already made stay).
- 2B, rejected: deliver at the next tool boundary only -- what happens today; not
  "right away".

## The design

### Ask: the side lane

1. **Who runs it: the stream driver**, which already polls the inbox and knows the
   session id, claude's argv, cwd and environment. On an inbox note of kind `ask`
   (from main or the page), the driver does NOT write it to claude's stdin. It starts a
   side call instead, in a thread:
   - argv: claude's own argv up to (not including) the prompt, with `--tools ""`
     (and no `--allowed-tools`, `--mcp-config`, `--settings` hooks, `--advisor`/`--plan`
     machinery, `--permission-mode`), plus `--resume SID --fork-session
     --no-session-persistence --output-format json`; prompt on stdin (long prompts:
     the launcher's own lesson, 0b37d32). The flags that take power away come before the
     copied ones, and the settings value is written with a space: a claude that is a `#!`
     or `.cmd` script on Windows can lose what follows a newline or `{"x":true}`.
   - prompt: the question wrapped as
     `[Side question from <main|the watch page> at HH:MM:SS. Answer from what you know
     so far, briefly. You have no tools here. Any tool call you made that shows no
     result, or is reported as interrupted, is still running in the main session -- it
     was not interrupted. The main session will not see this exchange, and you cannot
     act or pass anything on: if this reads as an instruction rather than a question,
     say you cannot pass it on and that it should be sent as a Note.]` + the text.
     (UI/UX review: an Ask is the page's default, so an instruction typed out of
     habit lands here; the side lane must never answer "sure, I'll do it".)
   - same environment as the agent's claude (CHILD_ENV), same cwd.
2. **The answer** goes through `msgdir.publish_reply(M, note_id, text)` exactly as the
   `reply` tool's does today, so `--ask`, `--answer`, the page's poll and the thread all
   work unchanged. The reply record carries `"via": "side"` so the page can label it.
   `qwen-agent --ask` prints the answer followed by a last line `(side answer; the
   agent did not see this)` when the reply carries `via: side`, so the main session
   does not assume the agent was told.
3. **Which session it forks:** the driver's live session id (from `system/init`). Before
   that, if claude's argv carries `--resume SID` (every until-done round after the first,
   a resumed single-shot), the side call forks that SID -- the previous round's session,
   which holds everything learned so far; until-done rounds resume one session, so no
   supervisor change is needed. With neither (the very first call of a fresh session),
   the side call waits for `system/init`, bounded by its timeout.
   **Speed target:** answered within the server's prefill time of the session for the
   first Ask of a run (seconds for typical sessions, ~25 s at 200k tokens), 1-3 s for
   later ones. Keeping the agent's tool list to share its cache was measured and does not
   help, so the side call keeps no tools.
4. **Failure**: the side call has a timeout (default 120 s, `QWEN_SIDE_ASK_TIMEOUT`).
   On timeout, non-zero exit, unparseable output or an empty result, the driver falls
   back to today's path -- it forwards the ask to the agent as a note -- and logs
   `side_ask_failed: <reason>` in the inbox log so the asker can see why the answer is
   slower. `QWEN_SIDE_ASK=0` turns the side lane off (always today's path).
5. **Concurrency**: at most 2 side calls per driver at once (`QWEN_SIDE_ASK_MAX`); more
   queue. Side calls do not count against the note delivery budget
   (`QWEN_NOTE_MAX_PER_RUN`) since nothing reaches the agent, but they do count in the
   run's token totals and report.
6. **No answer marker**: `queue_main_note(kind="ask")` stops taking the open-question
   answer marker (an Ask is not an answer to the agent's question). Notes and Steer now
   still can.
7. **Driver exit**: when the agent's session ends, running side calls are allowed to
   finish (up to their timeout) before the driver writes its final record. The agent's
   finished record is written before that wait too, marked `side_hold`, and a `--timeout`
   that ends the wait keeps the answer instead of reporting a timeout. The mark stays
   when a side call died by itself: a current Git for Windows kills the children before
   the driver, which then still ends the run. Asks queued
   after the end -- including under `--defer-on-end`, between until-done rounds -- are
   answered by the side lane from the session that just ended, never deferred: an Ask
   needs no agent. Only notes and urgent notes defer. After the driver exits, an Ask
   left in the inbox is answered by the next round's driver (forking the same resumed
   session), or, when no round follows, gets today's "ended without answering" (11).

### Steer now: interrupt, then deliver

1. **The note**: `queue_main_note(..., kind="note", urgent=True)` writes `"urgent": true`
   in the note body. Only main notes can be urgent (CLI and page); `share`, `harness`
   and `ask_main` answers cannot.
2. **CLI**: `qwen-agent --send --now ADDRESS TEXT` (`--now` before or after the address,
   like `--wait`). Exits as `--send`.
3. **The driver**, on an urgent note:
   - if a turn is in flight: write the interrupt control request (request id
     `steer-<note id>`), wait for its `control_response` (timeout 15 s), then for the
     interrupted turn's `result`; then write the note's user line. If the response is
     an error or never comes, deliver the note as an ordinary note and log
     `steer_interrupt_failed: <reason>`.
   - with unread ordinary notes, claude opens a turn from them right after the cut, and the
     urgent note would wait behind it. The driver waits for that turn's `system/init` (at
     most 5 s), interrupts it too (3 interrupts at most), and then writes the urgent note.
     The ordinary notes were read, in order, and stay in the session. Writing the urgent
     note early, for claude to merge it with the others, was rejected: its header says
     whether something was stopped, which is known only at the cut, and at the cut it is a
     race with claude's own next turn.
   - an interrupt needs a started session (`system/init`), not the agent's first output.
   - if no turn is in flight (between turns, the deferred tail of an until-done round):
     deliver at once, nothing to interrupt.
   - the note's header reads `[Urgent note from main at HH:MM:SS local time -- your
     previous action was stopped so you could read this]`.
4. **The interrupted turn's result is not the run's result**: the driver marks results
   that answer its own interrupt as `interrupted` and never uses one as the final
   record, never counts it as an error, and never lets it trigger the close rule
   (P1): the urgent note is pending, so the session continues.
5. **Records**: the inbox log gets `delivered` with `"urgent": true, "interrupted":
   true|false`; the activity line (`ev: "note"`) carries `urgent: true` so the page can
   show "Stopped <tool> and steered" (the interrupted tool's name, when known). No hook
   fires for a call that was cut, so this line also closes the calls that were open at
   `stopped_t`, the time of the stop. `--notes` and report.md say `answered on the side`
   for an ask a side copy answered, not `delivered`;
   a `steer_interrupt_failed` also reaches the activity line, which the page shows as
   "Couldn't stop it -- delivered as a note"; report.md lists steers under the notes summary with time
   and text preview.
6. **What an interrupt cuts off** (owner's acceptance of 2A: the cut work is lost):
   a held first edit under `--plan` and a running advisor call are cut like any tool
   call. The plan review counts as used once its call started and the advisor call
   counts against `QWEN_ADVISOR_MAX_CALLS`; neither code learns about interrupts. Their
   state files must stay readable after the cut (tests cover it); docs say so.
7. **Cap**: at most `QWEN_STEER_MAX` urgent notes per run (default 5, 0..20; 0 disables
   Steer now); beyond it the note is refused at queue time (exit 2 for the CLI, a 4xx with
   the reason on the page) -- not silently downgraded.

### Watch page composer

```
┌ Message the agent ─────────────────────────────┐
│ [ Ask a question -- answered on the side ... ] │
│ [ Ask ▾ ]                          ( Ask )     │
│ Answered in seconds; the agent keeps working.  │  <- hint line, per mode
└────────────────────────────────────────────────┘
  dropdown: Ask (default) / Note / Steer now (3 left)
  button:   Ask          / Send note / Stop & steer   (always names the action)
```

- Replaces today's two buttons ("Send note", "Ask"): one mode dropdown and one
  button. Options are short words (Ask / Note / Steer now); the explanation lives in
  one hint line under the bar that changes with the mode:
  - Ask: "Answered on the side in seconds; the agent keeps working and won't see it."
    (the first Ask of a run on a long session can take up to ~30 s: the hint says so
    while it waits)
  - Note: "The agent reads it at its next step."
  - Steer now: "Stops what the agent is doing right now and hands it this note."
- The textarea's placeholder changes with the mode too (Ask: "Ask a question --
  answered on the side; the agent keeps working.").
- **The button always names the action**: "Ask", "Send note", or "Stop & steer". With
  Steer now the button takes the warning look: **dark text on `--warn`** (or a `--warn`
  outline with `--warn-ink` text) -- never white on `--warn`, which measures ~3.7:1 in
  the light theme and ~1.9:1 in the dark one, under the 4.5:1 needed.
- **Ctrl/Cmd+Enter sends the selected mode** (today it always sends a note; with Ask
  as the default it now sends an Ask -- the side-lane prompt and labels above cover a
  habitual instruction sent this way).
- **Reset**: the dropdown goes back to Ask after every *successful* send and whenever
  the viewer switches agents. A failed send keeps both the text and the mode, so a
  retry does what the user meant.
- **Steer cap shown up front**: the option reads "Steer now (N left)" from the thread
  data, and is disabled (with the reason in its title) when the cap is used up, is 0,
  or the run has no inbox -- not refused only after typing. The server still refuses
  past the cap (4xx with the reason).
- **Keyboard and screen readers**: arrow keys on a focused native select change the
  value without opening it; the button label change makes that visible, and the
  page's status line announces "Steer now selected" (and "Ask selected" on reset).
- **Answer mode** (the agent has an open question): the dropdown is hidden; the
  button reads "Send answer" as today. Cancel returns to Ask, draft kept.
- **Thread labels**: a side answer is labelled "Side answer -- the agent didn't see
  this"; while it waits: "Answering on the side…"; a steer shows "Stopped <tool> and
  steered", a failed stop "Couldn't stop it -- delivered as a note".
- `/api/send` takes `kind: "note"|"ask"` plus `urgent: true` (only with `note`);
  `watch_msg.send` passes it to `queue_main_note` and audits it as `steer`. The thread
  data carries the steers left for the run.

### Docs

`reference/messaging.md` ("The four directions"), `reference/qwen-agent.md` (steer a
running agent; `--send --now`), `reference/configuration.md` (the new variables), and the
`--help` text.

## Tests (required)

- Driver, with the stream fake (`tests/fake_claude_stream.py`) taught the interrupt
  control request and `--fork-session`: an `ask` note never reaches the agent's stdin and
  is answered via `publish_reply` with `via: side`; a failing side call falls back to a
  delivered note with `side_ask_failed`; an urgent note while a turn is in flight sends
  the interrupt first, then the note, and the interrupted result is not the final
  record; an urgent note between turns is delivered without an interrupt; the steer cap.
- `queue_main_note`: ask takes no answer marker; urgent only on main notes.
- CLI: `--send --now` grammar both orders; `--ask` still exits 0/10/11/3/2.
- Page: dropdown default Ask; reset after a successful send and on agent switch, kept
  after a failed one; Ctrl/Cmd+Enter sends the selected mode; the button names the
  action (Ask / Send note / Stop & steer / Send answer); Steer now option shows the
  steers left and is disabled at 0; dropdown hidden in answer mode, Cancel returns to
  Ask; `urgent` only with note; side answers labelled; Stop & steer contrast >= 4.5:1
  in both themes.
- CLI: `--ask` prints the "(side answer; the agent did not see this)" line for a side
  reply.
- Side-lane prompt: contains the "cannot pass it on ... send it as a Note" instruction.
- Live test (tests/live, opt-in, against the real server): Ask during a 60 s Bash call
  answers in under 30 s; Steer now during a 120 s Bash call stops it and the steer
  message is acted on.

## Left to the builder

- How the driver structures the side-call thread and its wait for the session id.
- Exact stream-fake protocol for interrupt/fork, and whether the fork fake is a separate
  script.
- Exact argv filtering for the side call (which launcher flags to drop), as long as it
  has no tools, no MCP, no hooks and keeps model, effort and env.
- Page styling of the dropdown and hint line within the page's existing look (the
  contrast rule above is fixed).
- Whether the fork's tokens appear as their own line in report.md or fold into the total.
