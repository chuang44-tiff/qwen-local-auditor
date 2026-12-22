# Instant Ask and Steer now Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An Ask to a running local agent is answered in seconds without touching the agent, and a Steer now stops what the agent is doing and hands it a note at once, from both the CLI and the watch page.

**Architecture:** The stream driver, which already polls the inbox and owns claude's stdin, gains two behaviours. An `ask` note starts a tool-less forked `claude -p --resume SID --fork-session` (new module `lib/side_ask.py`) whose answer is published as the ordinary reply. An `urgent` note makes the driver send Claude Code's interrupt control request before writing the note. The page's composer becomes one mode dropdown and one button.

**Tech Stack:** Python 3.8+ stdlib only, Bash 3.2, one self-contained HTML/JS page (ES5 style, no build), pytest, node for page tests.

**Spec:** `docs/superpowers/specs/2026-12-21-instant-ask-and-steer-design.md`

## Global Constraints

- All paths below are relative to `skill/local-auditor/` unless they start with `tests/` or `docs/`.
- Python 3.8 syntax, stdlib only. `lib/watch.py` stays importable with no `lib.*` import at load.
- The side call has no tools, no MCP servers, no hooks, no write access, and leaves no session file.
- An Ask writes nothing to the agent's stdin unless the side lane failed or is off.
- Only main notes of kind `note` can be urgent. Never `share`, `harness`, `ask`, or an `ask_main` answer.
- Settings are read with `watch._setting(name, default)` (environment, then config file): `QWEN_SIDE_ASK` (default 1; `0` = off), `QWEN_SIDE_ASK_TIMEOUT` (120 s), `QWEN_SIDE_ASK_MAX` (2, minimum 1), `QWEN_STEER_MAX` (5, clamped 0..20), `QWEN_STEER_TIMEOUT` (15 s; the design's fixed 15 s, made a setting so tests can shorten it). A malformed value means the default.
- Note text never enters `notes.jsonl`, the activity file or the audit file. A tool's NAME may; its input may not.
- `reference/messaging.md` must stay under 120 lines (118 today) and `SKILL.md` at 199 or fewer (199 today): edit lines in place there.
- Each task ends with a local commit on `instant-ask-steer`. Shipping (Task 8) squashes them.
- Run tests with the project's Python; there is no `pytest -n`. Known local failures unrelated to this work: 4 probe tests in `test_cli_deep.py`, and `test_run_restores_the_environment` when `GIT_OPTIONAL_LOCKS` is set.

## Decisions made while planning

These refine the design where the code left a choice.

- **State on disk.** A side ask's file stays in `new/` until it is answered. That keeps stdin open (`close_policy` already checks `new/`), so a failed side call can still fall back to the agent, and a killed driver leaves the ask for the next round.
- **Log lines.** Start: `state: "queued", reason: "side"`. Answered: `state: "delivered", reason: "side"`. Fallback: the later `delivered` line carries `reason: "side_ask_failed: <why>"`.
- **No main count.** A side ask does not bump `seen/main-count` and gets no `seen/ask-<id>` marker: the agent never saw it.
- **Header honesty.** The "[Urgent note ... your previous action was stopped ...]" header is used only when something was really stopped. Otherwise the ordinary note header is used.
- **No message dir** (`--msg-dir` absent): there is nowhere to publish a reply, so an ask takes today's path.
- **Side argv is a whitelist**, so a flag added to the launcher later can never give the side call power by accident.

## Review Focus

1. The page repaints every 2.5 s and re-grafts the composer node, which closes an open native dropdown: a person must have time to pick a mode. (Task 6)
2. An Ask in the first second of a run, when the session file does not exist yet ("No conversation found"): it should retry, not fail. (Task 3)
3. The agent's turn ends by itself in the same instant as the interrupt: the real answer must be kept, and the note still delivered. (Task 4)
4. Steer now cuts off a plan review or advisor call that holds the advisor lock: the next call must not wait minutes for a dead holder. (Task 4)
5. Two Steer nows in quick succession: both reach the agent in order, with one interrupt in flight at a time. (Task 4)

---

### Task 1: Notes, reply records and the sender CLI

**Files:**
- Modify: `lib/notes.py` (`HEADER_PREFIXES`, `log_note`, `validate_note_body`, `render_note`, `queue_note`, `take_pending`, `_parse_send`, `cmd_send`, `queue_main_note`, `_print_reply`, `USAGE_SEND`)
- Modify: `lib/msgdir.py` (`publish_reply`)
- Modify: `qwen-agent.sh` (help text, STEERING section near line 510)
- Test: `tests/test_notes.py`, `tests/test_notes_render.py`, `tests/test_ask_cli.py`, `tests/test_answer_question_cli.py`

**Interfaces — Produces:**
- `notes.side_ask_on() -> bool`; `notes.steer_max() -> int`
- `notes.steers_used(inbox) -> int`: distinct ids whose `queued` log line has `urgent: true`
- `notes.queued_via(inbox, note_id) -> str | None`: `via` of the id's first log line
- `notes.log_note(..., extra=None)`: `extra` is a dict merged into the line; allowed keys `urgent`, `interrupted`, `tool`, anything else raises `NotesError`
- `notes.queue_note(..., urgent=False)`: writes `"urgent": true` in the body and on the queued log line only when true
- `notes.queue_main_note(address, text, kind="note", via=None, answer_q=None, urgent=False)`
- `notes.render_note(body, now_t=None, interrupted=False)`
- `notes.take_pending(inbox, reason, skip_kinds=())`: skipped notes stay in `new/`, unlogged
- `msgdir.publish_reply(M, note_id, text, via=None)`: `via` is stored in the reply body when given

- [ ] **Step 1: Write the failing tests**

`tests/test_notes_render.py`:

```python
def test_urgent_header_only_when_interrupted():
    body = {"id": NID, "t": 0, "from": "main", "kind": "note", "text": "stop", "urgent": True}
    cut = notes.render_note(body, interrupted=True)
    assert re.fullmatch(r"\[Urgent note from main at \d\d:\d\d:\d\d local time -- your "
                        r"previous action was stopped so you could read this\]\nstop", cut)
    assert notes.render_note(body).startswith("[Note from main at ")

def test_new_headers_cannot_be_imitated():
    assert notes.imitates_header("[Urgent note from main at 10:00:00")
    assert notes.imitates_header("[Side question from main at 10:00:00")
```

(`NID` is any id matching `notes.NOTE_ID_RE`.)

`tests/test_notes.py`, one test per line, each driving a real inbox under `tmp_path`:

```python
def test_urgent_is_refused_outside_main_notes():
    # validate_note_body raises NotesError for urgent=True with kind ask, share or
    # harness, and for urgent values other than True (e.g. "yes", 1); a note passes

def test_queue_note_urgent_rides_body_and_log():
    # body["urgent"] is True and the queued line has urgent True; without the
    # argument neither key exists at all

def test_log_note_extra_refuses_unknown_keys():
    # extra={"text": "x"} -> NotesError; extra={"tool": "Bash"} lands on the line

def test_steers_used_counts_ids_not_lines():
    # one urgent note with queued + delivered lines (both urgent) counts 1

def test_steer_cap_refuses_at_queue_time(monkeypatch):
    # QWEN_STEER_MAX=1: the 2nd queue_main_note(urgent=True) raises NotesError with
    # code EXIT_USAGE and message "steer limit reached: 1 of 1 used in this run";
    # new/ holds one file. QWEN_STEER_MAX=0: "steer now is turned off (QWEN_STEER_MAX=0)"

def test_steer_max_clamps(monkeypatch):
    # "99" -> 20, "-3" -> 0, "abc" -> 5, unset -> 5

def test_take_pending_leaves_skipped_kinds():
    # one ask + one note, skip_kinds=("ask",): returns the note only; the ask file is
    # still in new/ and its only log line is still "queued"

def test_send_now_grammar():
    # --now ADDR TEXT and ADDR --now TEXT queue an urgent note; "ADDR -- --now" sends
    # the text "--now", not urgent; "ADDR TEXT --now" is exit 2; --ask --now is exit 2;
    # --answer-question ADDR q1 --now TEXT is exit 2
```

`tests/test_answer_question_cli.py`: replace the expectation around line 132. With an open question, `queue_main_note(addr, "how far?", kind="ask")` returns `answered is None` and leaves the marker free when the side lane is on. With `QWEN_SIDE_ASK=0` it also returns `None`. A following plain note and an urgent note each still take the marker.

`tests/test_ask_cli.py`:

```python
def test_side_answer_says_the_agent_did_not_see_it(note_env, tmp_path):
    # publish_reply(..., via="side"): --ask and --answer both end their stdout with
    # the line "(side answer; the agent did not see this)"; a reply without via does not
```

- [ ] **Step 2: Run them and watch them fail**

Run: `python -m pytest tests/test_notes.py tests/test_notes_render.py tests/test_ask_cli.py tests/test_answer_question_cli.py -q`
Expected: the new tests FAIL (unknown argument or attribute); the others pass.

- [ ] **Step 3: Implement the signatures above in `lib/notes.py` and `lib/msgdir.py`**

- Add `"[Urgent note from"` and `"[Side question from"` to `HEADER_PREFIXES`.
- `_parse_send(argv, allow_trailing_wait=False, flags=None)`: `--now` is accepted only when `flags` is a set, before TEXT, and adds `"now"` to it. The 3-tuple return stays. Pass `flags` through the `--wait=` recursion.
- `queue_main_note`: raise `NotesError(..., EXIT_USAGE)` if `urgent` comes with `kind != "note"` or with `answer_q`. Check the cap after `resolve_address` and before any marker is taken. Skip the whole marker branch for `kind="ask"`.
- `_print_reply` prints the side line last, also after a cut notice.

- [ ] **Step 4: Update the help text in `qwen-agent.sh`**

After the `--send ADDRESS` entry add:

```
      --now            With --send: stop what the agent is doing right now and
                       hand it this note at once. The tool call it was running is
                       lost; edits already made stay. At most QWEN_STEER_MAX
                       (default 5) per run.
```

Reword `--ask`: "Ask a running agent a question. A side copy of its session answers in seconds; the agent is not disturbed and does not see it. --wait S caps the wait (default 600 s)."

- [ ] **Step 5: Run the tests again**

Run: the Step 2 command plus `tests/test_msgdir.py tests/test_answer_marker.py tests/test_watch_msg_send.py`
Expected: PASS.

- [ ] **Step 6: Commit** — `git commit -am "notes: urgent notes, the steer cap, side replies, --send --now"`

---

### Task 2: The side call (`lib/side_ask.py`)

**Files:**
- Create: `lib/side_ask.py`
- Modify: `tests/fake_claude_stream.py`
- Test: `tests/test_side_ask.py` (new)

**Interfaces — Produces:**
- `side_ask.side_argv(claude_argv, session_id) -> list[str]`
- `side_ask.resume_id(claude_argv) -> str | None`: the value of `--resume`, if present
- `side_ask.side_prompt(text, via, now_t) -> str`
- `side_ask.run(argv, prompt, timeout, on_spawn=None) -> dict`: `{"text": str, "usage": dict}`; raises `side_ask.SideError(reason)`. `on_spawn(proc)` receives the Popen.
- The fake: with `--fork-session` in argv it acts as a fork, not a stream session.

- [ ] **Step 1: Teach the fake to be a fork**

When `--fork-session` is in argv, `main()` branches before `check_flags`: read all of stdin, append `{"argv": [...], "stdin": "..."}` as one line to `$FAKE_SIDE_FILE`, drop marker `m_side`, then follow `$FAKE_SIDE_MODE`:

- `ok` (default): one JSON object `{"type":"result","is_error":false,"result":"side answer","usage":{"input_tokens":50,"output_tokens":5}}`, exit 0
- `error`: the same with `is_error: true`
- `empty`: `"result": ""`
- `garbage`: prints `not json`
- `fail`: exits 1
- `hang`: sleeps 60 s
- `gate`: waits for gate file `g_side`, then behaves as `ok`
- `noconv_once`: the first call prints `No conversation found with session ID: X` to stderr and exits 1; later calls behave as `ok` (count calls by the lines in `$FAKE_SIDE_FILE`)

- [ ] **Step 2: Write the failing tests**

```python
ARGV = ["claude", "-p", "--model", "M", "--allowed-tools", "Bash,Edit", "--disallowedTools", "X",
        "--effort", "high", "--setting-sources", "user", "--autocompact", "90", "--tools", "Bash",
        "--mcp-config", "m.json", "--settings", "s.json", "--append-system-prompt", "SYS",
        "--permission-mode", "acceptEdits", "--restricted", "--add-dir", "D", "--resume", "old"]

def test_side_argv_keeps_the_model_and_nothing_that_acts():
    assert side_ask.side_argv(ARGV, "SID") == [
        "claude", "-p", "--model", "M", "--effort", "high", "--setting-sources", "user",
        "--autocompact", "90", "--append-system-prompt", "SYS", "--add-dir", "D",
        "--settings", '{"disableAllHooks":true}', "--strict-mcp-config",
        "--resume", "SID", "--fork-session", "--no-session-persistence",
        "--output-format", "json", "--tools", ""]

def test_side_argv_keeps_an_interpreter_prefix():
    assert side_ask.side_argv(["python", "fake.py", "--model", "M"], "S")[:4] == \
        ["python", "fake.py", "--model", "M"]

def test_side_argv_drops_a_flag_it_does_not_know():
    assert "--new-power" not in side_ask.side_argv(["claude", "--new-power", "x"], "S")

def test_side_prompt_wording():
    p = side_ask.side_prompt("how far?", "page", 0)
    assert p.startswith("[Side question from the watch page at ")
    assert p.endswith("]\nhow far?")
    for need in ("You have no tools here", "still running in the main session",
                 "will not see this exchange", "cannot act or pass anything on",
                 "sent as a Note"):
        assert need in p
    assert side_ask.side_prompt("x", None, 0).startswith("[Side question from main at ")
```

Then `run` against the fake: `ok` returns the text and usage; `error`, `empty`, `garbage`, `fail` and `hang` (timeout 1) raise `SideError` whose reason starts with `error result`, `empty answer`, `unreadable output`, `exit 1` and `timeout` respectively. A 40,000-character prompt reaches the fake's stdin whole and is absent from its argv. After `hang`, the child's pid is gone.

- [ ] **Step 3: Run them** — `python -m pytest tests/test_side_ask.py -q`. Expected: FAIL, no module `lib.side_ask`.

- [ ] **Step 4: Implement `lib/side_ask.py`**

- Whitelisted flags with a value: `--model --effort --setting-sources --autocompact --append-system-prompt --add-dir`. Whitelisted bare flag: `-p`. Leading tokens before the first `-` token are kept.
- The prompt text is the design's bracketed paragraph verbatim, clock from `notes.fmt_clock`.
- `run`: prompt on stdin as UTF-8; `start_new_session` on POSIX; stdout and stderr captured. Retry every 2 s, within the same `timeout`, only when stderr contains `No conversation found`. On timeout kill the process group (POSIX) or the process (Windows) and wait.

- [ ] **Step 5: Run the tests** — Step 3's command plus `tests/test_stream_driver.py`. Expected: PASS.

- [ ] **Step 6: Commit** — `git add -A && git commit -m "side_ask: a tool-less fork that answers one question"`

---

### Task 3: The driver answers asks on the side

**Files:**
- Modify: `lib/stream_driver.py` (`Driver`, `merge_results`, `run`, module docstring)
- Modify: `lib/supervisor.py` (`_drain_inbox`, line 939)
- Test: `tests/test_stream_driver.py`, `tests/test_msg_wiring.py`, `tests/test_supervisor_questions.py`, `tests/test_team_relay.py`

**Interfaces:**
- Consumes: Task 1's `side_ask_on`, `queued_via`, `log_note`, `take_pending(skip_kinds)`, `publish_reply(via=)`; all of Task 2.
- Produces: the record gains `side_asks: int`, only when at least one was answered; side usage is added into `usage`. Class attribute `Driver.side_on = False`, so a driver built without `__init__` keeps today's path. `Driver._stop_side()` kills every running side process.

- [ ] **Step 1: Extend the test harness**

`Run` in `tests/test_stream_driver.py` gains `msg_dir=False` (when true: `msgdir.init_msgdir(tmp/"msg")`, pass `--msg-dir`, expose `run.msg`), a `side_calls()` helper that parses `FAKE_SIDE_FILE`, and `ask(text)` that queues with `kind="ask"`. Its env sets `QWEN_CONFIG` to a nonexistent path, because the driver now reads the config file.

- [ ] **Step 2: Write the failing tests**

```python
def test_ask_is_answered_on_the_side_while_a_tool_runs(tmp_path):
    # gated at g_tool, poll 0.2: the reply appears BEFORE g_tool is released, with
    # text "side answer" and via "side"; received() holds only the prompt;
    # the ask is in delivered/, its log is queued / queued(side) / delivered(side);
    # main_count == 0 and ask_seen is False; the record has side_asks == 1,
    # notes_delivered == 0, note_ids == [], and input_tokens grew by 50

def test_failed_side_call_falls_back_to_the_agent(tmp_path):
    # FAKE_SIDE_MODE=fail: received()[1] starts "[Question from main"; ask_seen is
    # True; the delivered line's reason is "side_ask_failed: exit 1"

def test_an_ask_before_the_session_file_exists_is_retried(tmp_path):
    # FAKE_SIDE_MODE=noconv_once: answered with via "side", len(side_calls()) == 2

def test_side_lane_off_is_todays_path(tmp_path):          # QWEN_SIDE_ASK=0
def test_no_msg_dir_is_todays_path(tmp_path):

def test_side_calls_run_two_at_a_time(tmp_path):
    # FAKE_SIDE_MODE=gate, 3 asks: side_calls() reaches 2 and stays 2 for 1 s; after
    # touching g_side all 3 are answered

def test_the_run_waits_for_a_running_side_call(tmp_path):
    # FAKE_SIDE_MODE=gate; the agent's result lands first; the driver is still alive
    # 1 s later; after g_side it exits 0 with the reply published

def test_ask_left_after_claude_died_is_answered_from_the_dead_session(tmp_path):
    # mode crash_mid_turn2 with one ask still queued: answered, via "side"

def test_defer_on_end_never_defers_an_ask(tmp_path):
    # defer=True, FAKE_SIDE_MODE=fail, mode crash_before_result: the ask stays in new/
    # with no "deferred" line; a plain note queued beside it does get one

def test_side_calls_use_the_resume_id_before_init(tmp_path):
    # unit test: Driver._side_session() returns session_id if set, else
    # resume_id(argv), else None

@posix_only
def test_sigterm_kills_a_running_side_call(tmp_path):     # FAKE_SIDE_MODE=hang
```

For the supervisor: `_drain_inbox` with an ask and a note pending returns a block holding only the note, and leaves the ask in `new/`. With `QWEN_SIDE_ASK=0`, or with `msg_dir=None`, it drains both as today. Set `QWEN_SIDE_ASK=0` in the existing tests in `test_msg_wiring.py`, `test_supervisor_questions.py` and `test_team_relay.py` that pin the old ask path (`test_marker_failure_sweeps_note` and the two that queue `kind="ask"`).

- [ ] **Step 3: Run them** — `python -m pytest tests/test_stream_driver.py tests/test_msg_wiring.py tests/test_supervisor_questions.py tests/test_team_relay.py -q`. Expected: the new tests FAIL.

- [ ] **Step 4: Implement**

- `side_on = notes.side_ask_on() and bool(self.msg_dir)`, set in `__init__`. Keep `claude_argv` on the driver in `run()`.
- `_forward_pass`: when `side_on`, an ask is checked before the note cap. It goes into `seen_ids` and a FIFO `self.side_queue`; its file stays in `new/`. Start a queued ask when a session id is known and fewer than `QWEN_SIDE_ASK_MAX` threads run. An ask that has waited past `QWEN_SIDE_ASK_TIMEOUT` with no session id fails with reason `no session yet`.
- Resolve the side argv with `_resolve_claude`, as the main one is.
- The worker thread only calls `side_ask.run` and appends the outcome under `self.cond` with a wake. The main thread publishes, logs, moves files and calls `forward_note` for a fallback, so inbox state keeps its single owner. Store the failure reason on the forwarded entry; `_deliver` writes it on the `delivered` line.
- `publish_reply` returning False (already answered) counts as answered. A `MsgError` from it is a failure like any other.
- In `run()`, after claude has exited and before `_finalize_notes`: pick up asks still in `new/`, run them, and wait until none is running or a signal arrived. A failure here leaves the file in `new/` and is not retried by this driver.
- `_finalize_notes` skips asks when `side_on`. `_on_signal` and the abnormal `finally` call `_stop_side()`.

- [ ] **Step 5: Run the tests** — Step 3's command plus `tests/test_stream_parity.py tests/test_messaging_wiring.py tests/test_notes_render.py`. Expected: PASS.

- [ ] **Step 6: Commit** — `git commit -am "driver: answer an ask from a side fork, never on the agent's stdin"`

---

### Task 4: The driver interrupts for an urgent note

**Files:**
- Modify: `lib/stream_driver.py`
- Modify: `lib/advisor_mcp.py` (`_lock` and its release, lines 165 and 360)
- Modify: `lib/supervisor.py` (`_steering_rows`, line 1024)
- Modify: `tests/fake_claude_stream.py`
- Test: `tests/test_stream_driver.py`, `tests/test_advisor_mcp.py`, `tests/test_supervisor.py`

**Interfaces:**
- Consumes: Task 1's `render_note(interrupted=)` and `log_note(extra=)`.
- Produces: `merge_results(results, notes_delivered, note_ids, interrupted=frozenset())`, where `interrupted` holds indexes into `results`. The delivered log line and the `ev: "note"` activity line of an urgent note carry `urgent: true`, `interrupted: bool` and, when known, `tool: "<name>"`. On failure the delivered line's `reason` is `steer_interrupt_failed: <why>`, and the activity line carries `steer_failed: "<why>"`.

- [ ] **Step 1: Teach the fake the interrupt**

`read_stdin` also accepts `control_request` lines: append them to `FAKE_LINES_FILE`, drop marker `m_interrupt`, then follow `$FAKE_INTERRUPT`:

- `ok` (default): emit `{"type":"control_response","response":{"subtype":"success","request_id":ID}}`. If parked at `g_tool` or `g_result1`, leave the gate and emit a result with `subtype: "error_during_execution"`, `is_error: true`, `num_turns: 1`, no `result` key; then carry on to the note loop without the normal `result(1)`.
- `error`: respond with `subtype: "error"`, `error: "nope"`; keep running.
- `ignore`: say nothing; keep running.
- `natural`: respond success, then finish turn 1 with the normal `result(1)`.

- [ ] **Step 2: Write the failing tests**

```python
def test_urgent_note_interrupts_then_delivers(tmp_path):
    # gated at g_tool, never released. received() is, in order: the prompt; the
    # control_request with request_id "steer-<note id>" and request
    # {"subtype": "interrupt"}; the note, starting "[Urgent note from main at ".
    # Exit 0. The record: result "answer turn 2", is_error False, subtype "success",
    # num_turns == 2. Delivered line: urgent True, interrupted True, tool "Bash".
    # The activity line carries the same three keys and no text

def test_refused_or_silent_interrupt_delivers_an_ordinary_note(tmp_path):
    # FAKE_INTERRUPT=error -> reason "steer_interrupt_failed: nope";
    # FAKE_INTERRUPT=ignore, QWEN_STEER_TIMEOUT=1 -> "... no response in 1 s".
    # Header "[Note from main"; interrupted False; the run ends 0 once gates open

def test_turn_that_ends_by_itself_keeps_its_answer(tmp_path):
    # FAKE_INTERRUPT=natural: turn 1's result is not treated as interrupted (its
    # permission_denials are in the record); the note has the ordinary header,
    # interrupted False, no reason

def test_urgent_note_between_turns_sends_no_interrupt(tmp_path):
    # unit test on a stub driver with turn_in_flight False: _forward_pass queues only
    # the user line

def test_two_urgent_notes_go_in_order(tmp_path):
    # two urgent notes queued together: 2 control_requests at most, never two without
    # a response between them; both delivered, in queue order

def test_urgent_note_goes_before_waiting_ordinary_notes(tmp_path):

def test_only_an_interrupted_result_is_an_error_record(tmp_path):
    # claude dies right after the interrupted result: is_error True and subtype
    # "error_during_turn"

def test_merge_results_skips_interrupted_errors_but_sums_usage():
    # results [interrupted, ok], interrupted={0}: is_error False, tokens summed
```

`tests/test_advisor_mcp.py`: a lock whose recorded pid is dead is taken over at once (under 2 s, not after `wait + 60`), and `count` still reads as spent; a lock whose pid is alive is waited for; a lock with no pid file keeps today's age rule.

`tests/test_supervisor.py`: `_steering_rows` marks a steered note's row `delivered, steered now (stopped Bash)`, an uninterrupted one `delivered, steered now`, and leaves other rows unchanged.

- [ ] **Step 3: Run them** — `python -m pytest tests/test_stream_driver.py tests/test_advisor_mcp.py tests/test_supervisor.py -q`. Expected: the new tests FAIL.

- [ ] **Step 4: Implement the driver side**

One steer at a time, held in `self.steer` and advanced by the main loop:

1. `_forward_pass` first looks for an urgent note (oldest first). With no turn in flight it forwards it. Otherwise it queues the interrupt line on `wqueue` with id `None`, and records `{note_id, body, path, tool, sent_at, results_at: len(self.results), acked: False}`.
2. While `self.steer` is set, no other note is forwarded. Side asks still run.
3. The steer completes when it is acknowledged AND a result with index `>= results_at` has arrived. That result is interrupted only if its `subtype` is `error_during_execution`; then its index joins `self.interrupted`.
4. It fails on an error response, or when `QWEN_STEER_TIMEOUT` passes without the acknowledgement or, after it, without the result (`no response in N s`, `no result in N s`). The note then goes out as an ordinary one. A late `error_during_execution` result after such a failure is still marked interrupted.
5. The main loop's `wait_for` sleeps at most until the steer's deadline, not the whole poll interval.

The reader additionally keeps `control_response` events (matched on `request_id`) and the NAME of the latest top-level `tool_use` (events with a `parent_tool_use_id` are ignored); a `tool_result` clears it. Update the docstring's allowlist sentence to say so.

In `merge_results`, the "last" record and the first errored turn come from non-interrupted results; sums cover all. When every result was interrupted, fall back to the last one.

- [ ] **Step 5: Implement the advisor lock**

`_lock` writes the holder's pid to `lock.pid` beside the `lock` folder. A waiter that finds a recorded pid dead (`notes.pid_alive`, imported lazily the way `_ledger` imports `watch`) removes both and retries. Release removes both.

- [ ] **Step 6: Run the tests** — Step 3's command plus `tests/test_advisor_hook.py tests/test_cli_plan.py tests/test_stream_parity.py tests/test_msg_wiring.py`. Expected: PASS.

- [ ] **Step 7: Commit** — `git commit -am "driver: an urgent note interrupts the turn, then is delivered"`

---

### Task 5: The page's server side

**Files:**
- Modify: `lib/watch_msg.py` (`send`, `thread`)
- Test: `tests/test_watch_msg_send.py`, `tests/test_watch_thread.py`

**Interfaces:**
- Consumes: Task 1's `steer_max`, `steers_used`, `queue_main_note(urgent=)`.
- Produces: `/api/send` accepts `urgent: true`. `thread()` adds `steer: {"left": int, "max": int}` at the top level. Note items gain `urgent: bool`, `interrupted: bool`, `tool: str | None`. Reply items gain `via: "side" | None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_send_urgent_queues_and_audits_as_steer(ask_run):
    # 200; the body in new/ has urgent True; the audit action is "steer"

def test_send_urgent_refusals(ask_run, monkeypatch):
    # kind "ask" + urgent -> 400 "only a note can steer now"; urgent "yes" -> 400
    # "urgent must be true or false"; past the cap -> 400 with the text
    # "steer limit reached: 5 of 5 used in this run"; nothing queued or audited

def test_thread_reports_steers_left(tmp_path, monkeypatch):
    # QWEN_STEER_MAX=3 and one urgent note: steer == {"left": 2, "max": 3}

def test_thread_marks_steered_notes_and_side_replies(tmp_path):
    # a delivered line with urgent/interrupted/tool gives those item fields; a side
    # reply's item has via "side"; an ordinary note has False, False, None
```

- [ ] **Step 2: Run them** — `python -m pytest tests/test_watch_msg_send.py tests/test_watch_thread.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Item fields come from the note's last log line, `urgent` from the body.
- [ ] **Step 4: Run the tests** — Step 2's command plus `tests/test_watch_flights.py tests/test_watch_send.py`. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -am "watch: steer from the page, steers left, side replies in the thread"`

---

### Task 6: The composer

**Files:**
- Modify: `lib/watch_page.html` (composer CSS near 451, `msgStateHtml`/`msgHtml` near 1975, composer JS 2107–2250, `paint` near 2450)
- Test: `tests/test_watch_office.py`, `tests/test_phase3_docs.py`

**Interfaces:**
- Consumes: Task 5's thread fields.
- Produces: `cMode` is `"ask" | "note" | "steer" | "answer"`, default `"ask"`. `composerSteer(f, steer)` updates the option. The select has `data-fk="compose:mode"`, the one button `data-fk="compose:send"`.

Exact copy:

| Mode | Option | Button | Placeholder | Hint line |
|---|---|---|---|---|
| ask | `Ask` | `Ask` | `Ask a question. It is answered on the side; <name> keeps working.` | `Answered on the side in seconds; the agent keeps working and won't see it.` |
| note | `Note` | `Send note` | `Write a note to <name>.` | `The agent reads it at its next step.` |
| steer | `Steer now (N left)` | `Stop & steer` | `Tell <name> what to do instead.` | `Stops what the agent is doing right now and hands it this note.` |
| answer | hidden | `Send answer` | `Your answer to <name>` | empty |

Thread copy:
- Side reply, who line: `<name>, HH:MM, side answer`, and under it `Side answer: the agent didn't see this`.
- Waiting ask with state `queued` and reason `side`: `Answering on the side…` plus the existing timer. After 5 s it adds `the first answer on a long session can take up to 30 s`.
- Ask whose reason starts `side_ask_failed`: `The side answer failed, so the agent was asked directly`.
- Interrupted note: `Stopped <tool> and steered`, or `Stopped the agent and steered` with no tool name.
- Failed steer: `Couldn't stop it; delivered as a note`.

- [ ] **Step 1: Update the tests that pin the old composer and write the new ones**

Rewrite `test_composer_is_a_kept_node_and_switches_modes`, `test_composer_copy_and_limits` and the `compose:note` half of `test_focus_and_caret_survive_the_swap` for one button and one select. `_MINI_DOM` nodes need `hidden` and `className` only. In `test_phase3_docs.py`, keep the `"Send note"` and `"Ask"` needles. New, driven under `_MINI_DOM`:

```python
def test_ctrl_enter_sends_the_selected_mode():
    # default -> body.kind "ask" and no urgent key; note -> kind "note", no urgent;
    # steer -> kind "note", urgent true; answer -> /api/answer

def test_mode_resets_only_after_a_successful_send():
    # steer + 200 -> cMode "ask", select.value "ask", box empty; steer + 400 -> cMode
    # still "steer" and the text kept; another agent's composer starts at "ask"

def test_cancel_answer_returns_to_ask_with_the_draft():
    # answer mode: select.hidden is true; Cancel -> cMode "ask", draft kept

def test_steer_option_counts_down_and_disables():
    # {"left":3,"max":5} -> "Steer now (3 left)"; {"left":0,"max":5} -> disabled, title
    # "All 5 steers for this run are used"; {"left":0,"max":0} -> disabled, title
    # "Steer now is turned off"

def test_mode_change_is_announced():
    # picking steer -> #sr-status says "Steer now selected"; a reset -> "Ask selected"

def test_repaint_waits_while_the_dropdown_is_open():
    # mousedown on the select: paint() does not swap; after change it swaps again and
    # the textarea has the focus; with no change, painting resumes after 15 s

def test_steer_button_contrast():
    # read --warn and the button's text colour from the light and both dark blocks;
    # the WCAG ratio is >= 4.5 in each

def test_thread_copy_for_side_and_steer():
    # msgHtml output for each of the five thread states above
```

- [ ] **Step 2: Run them** — `python -m pytest tests/test_watch_office.py tests/test_phase3_docs.py -q`. Expected: the new and rewritten tests FAIL.

- [ ] **Step 3: Implement**

- Build the select, hint and button once in `composerNode`, like the textarea; `setComposerMode` only changes their text, class and `hidden`. Tie the hint to the select with `aria-describedby` and label the select `How to send`.
- `.m-btn.steer{background:var(--warn);border-color:var(--warn);color:#14181d}` (dark text in every theme).
- `sendFromComposer(kind)` maps `steer` to `{kind:"note",urgent:true}`; only `ask` starts `pollAsk`.
- Repaint hold: `COMPOSER_OPEN` is the time of the select's `mousedown`, or of an Enter, Space or arrow key on it. `change` and `blur` clear it; `change` also focuses the textarea. `paint()` stores its data and returns while it is set and younger than 15 s.
- `paint` calls `composerSteer(COMPOSER, threads[sel].steer)` after `composerNode`.

- [ ] **Step 4: Run the tests** — Step 2's command plus `tests/test_watch.py`. Expected: PASS.

- [ ] **Step 5: Look at it in a browser**

Start `python lib/watch.py serve --host 127.0.0.1 --port 8791` with `XDG_CACHE_HOME` pointing at a scratch folder holding one fake running agent. Check light and dark themes, at 1280 and 400 px wide: open the dropdown and leave it open for 6 s; send in each mode; check the failure text. Stop that server by its own process id. The viewer on port 8790 is left alone.

- [ ] **Step 6: Commit** — `git commit -am "watch page: one send button with Ask, Note and Steer now"`

---

### Task 7: Docs and the live test

**Files:**
- Modify: `reference/messaging.md`, `reference/qwen-agent.md` ("Steer a running agent"), `reference/configuration.md` (table at 260), `SKILL.md` (lines 84–102)
- Create: `tests/live/run-ask-steer.sh`
- Modify: `tests/live/README.md`
- Test: `tests/test_phase2_docs.py`

- [ ] **Step 1: Write the failing doc test**

```python
def test_side_ask_and_steer_are_documented():
    # messaging.md, qwen-agent.md: "--now", "side answer"; configuration.md:
    # QWEN_SIDE_ASK, QWEN_SIDE_ASK_TIMEOUT, QWEN_SIDE_ASK_MAX, QWEN_STEER_MAX,
    # QWEN_STEER_TIMEOUT; SKILL.md: "--send <run id> --now"
```

- [ ] **Step 2: Update the docs.** They must say:
  - An Ask is answered by a side copy that cannot act; an instruction belongs in a note.
  - The first Ask of a run re-reads the session (about 4 s at 31k tokens, about 25 s at 200k); later ones take 1–3 s.
  - Steer now loses the running tool call, and a plan review or advisor call it cuts off still counts as used.
  - Exit codes are unchanged. An Ask between rounds waits for the next round's agent to start.
  - In `messaging.md`'s caching section, an `--ask` no longer makes a unit uncacheable unless the side lane failed.
- [ ] **Step 3: Write `tests/live/run-ask-steer.sh`**, reusing `run-acceptance.sh`'s config reading and quiet-server check. It starts one agent told to run `sleep 120` in Bash and then report. While that runs it checks: `--ask` answers in under 30 s and prints the side line; the agent is still in the same tool call afterwards; `--send --now "Stop waiting. Reply with only the word STEERED."` ends the run with `STEERED` in under 60 s. It prints `PASS ask` and `PASS steer`.
- [ ] **Step 4: Run** `python -m pytest tests/test_phase2_docs.py tests/test_phase3_docs.py tests/test_skill_doc.py tests/test_public_hygiene.py -q` and `shellcheck tests/live/run-ask-steer.sh`. Expected: PASS, no output from shellcheck.
- [ ] **Step 5: Commit** — `git add -A && git commit -m "docs: side answers and Steer now; a live test for both"`

---

### Task 8: Verify and ship

- [ ] **Step 1: Full local checks** — `python -m pytest -q`, `ruff check .`, `shellcheck install.sh skill/local-auditor/*.sh tests/*.sh tests/live/*.sh`. Expected: only the known local failures from Global Constraints; compare anything else against `main`.
- [ ] **Step 2: Live test from the repo copy** — `bash tests/live/run-ask-steer.sh`. Expected: `PASS ask`, `PASS steer`. If the server is busy with another session's run, wait for it.
- [ ] **Step 3: Whole-branch review** per the chosen execution skill; fix what it confirms.
- [ ] **Step 4: Ship** — squash to one commit, push it to `ci-fix`, wait until linux, linux-python-3.10, macos-bash-3.2, windows-git-bash and lint are all green, then fast-forward `main`.
- [ ] **Step 5: Install, only when nothing is using the installed copy** — list processes whose command line contains `skills\local-auditor`. If a run is live, wait and tell its session. Then `bash install.sh`, compare with `diff -rq`, and restart the viewer on port 8790.
