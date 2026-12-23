---
name: local-auditor
description: Get a free, independent second opinion from a locally served model, run headless through the `qwen-agent` CLI. Use for reviewing a diff, a file you just wrote or a script before it runs, a cross-model check of your own conclusions, writing a failing reproduction test with `--test`, or explaining why code differs from a spec. Trigger on "audit this", "second opinion", "review this with qwen", "have the local model look at it", "check my reasoning", "prove it with a test", "why does this differ from the spec". For the same question over many files or items, use local-sweep instead.
---

# Local auditor

## What this is

`qwen-agent` spawns a **separate headless Claude Code process** pointed at a locally
served model instead of the Anthropic API. Claude Code routes providers session-wide, so
a subagent cannot be pointed elsewhere — a separate process is the mechanism.

It costs no frontier tokens. That changes what is worth doing: you can afford to check
things you would otherwise assert, and to read things you would otherwise skim.

**`qwen-sweep`** runs the same lane over many items at once, with the reliability
machinery that a batch needs (locking, withholding, retry, collation).

## The design rule that makes it work

**Ask it for extraction, not judgment.** It is excellent at "what does this line say,
cite it" and unreliable at "is this good". Every measured failure of this lane came from
asking for judgment where evidence was what was needed. Build the context and ask what
is in it; do not hand it a question and hope.

Corollary: **hand it path headers.** Citations were 35/35 correct when the context
carried real paths, and ~40% were bare filenames when it explored freely.

(The numbers in this skill were measured on one self-hosted model and one codebase.
They show which failure modes exist; the rates on your setup will differ.)

## Preflight — every session, before trusting anything

```bash
qwen-agent --preflight-only
```

Exit 0 means the server is up, a model is actually served (the configured one, or the only one), a working
python was found by RUNNING it, and a `claude` binary is on `PATH`. Exit 3 means the server, key or model check
failed (the message names what and lists the models that ARE served); 8 is a missing claude or python, 2 a bad flag.
The endpoint lives in `~/.config/qwen-agent/config` (`QWEN_BASE_URL`, optionally
`QWEN_MODEL`).

## Single-shot: the common case

```bash
qwen-agent -r auditor -C <dir> "Name the three largest Python files and their line counts."
qwen-agent -r auditor -C <dir> -f brief.md -o out.md
```

- `-C <dir>` is the working directory. **Scope it tightly.** A bounded directory is the
  single biggest lever on output quality.
- Roles: `auditor` (grounded, cites `path:line`), `mechanic` (may edit), `plain`. Pass
  `-r auditor` for review work: with no `-r` there is no role prompt at all.
- Browser/UI audits use `-r tester` — a real browser through Playwright (`--headed` to watch).
- `--desktop APP` drives one native application (Windows, macOS, Linux X11) through `qla-desktop`: screenshots, crops with a grid, clicks, keys, window resize. Real input on the real desktop, unsandboxed; needs Pillow.
- `--advisor claude-opus-5-5` (the recommended model, for `--plan` too; experimental, not proven effective; off unless the config file sets `QWEN_ADVISOR` or you type it): the session may ask Opus for advice through your claude login (4 asks per run; questions, attached files and any file Claude reads with its read tools leave the machine; secret-looking files are never attached, but the filter does not cover reads, and `QWEN_CLAUDE_TOOLS=0` removes them). `--plan MODEL` and `--rescue MODEL` are the other two calls, `--show-claude` prints the effective settings. Read the advisor log: the session may ignore the advice.
- Scripted UI suites: `qwen-agent --scenarios suite.md` runs a written scenario file through the tester and scores it (exit 9 = a scenario FAILED or BLOCKED; `reference/qwen-agent.md`, "Scripted UI suites").
- Repeated UI checks: record once — `qwen-agent --scenarios suite.md --record DIR` (the scripts are kept only when replaying them reproduces what the run recorded) — then `qwen-agent --replay DIR`, which reruns them with no model at all: seconds, deterministic for the same page state, exit 9 for a FAILED or ERRORED scenario or a folder that kept no script. Both run the model-written scripts with node, as the user, unsandboxed and with network access: replay only folders you recorded or have read.
- A bare run never writes the user's files, and MCP servers are dropped. Writing to the
  tree requires `--write` or an explicit `--toolset` naming Edit/Write/Bash.
- `-o` is relative to your current directory, never to `-C`.
- DEPTH IS THE DEFAULT: a plain `-r auditor` run already gets the deep auditor text, a
  review round, subagent delegation and — being read-only, in a git repo — a throwaway
  sandbox with a shell, Edit and Write. The harness only reads the user's tree there,
  but the shell is not confined: it runs as the user, with their network. `--shallow`
  (or `--read-only`) is the strict `Read,Glob,Grep` quick-question mode without any of
  it (1800 s default timeout; a depth run defaults to 3600 s); `--deep` types all
  four switches at once with their refusals
  (`reference/qwen-agent.md`, "Depth: the default").

Every foreground `qwen-agent` run (not `-w`, `--dry-run`, `--interactive`, `--preflight-only`, `--show-claude`)
and every `qwen-swarm` run prints one more line, `watch: <url>`: the run's live page — phases with
seat usage, agents with state and timings, the last events. The page shows names, roles, states and
timings, the goal or title, the coder report's one-line stop reason and the events' why/attention text,
and per agent the tool it is on right now with a trimmed INPUT (a path, a pattern, or the start of
its command) — never prompts, transcripts, model reasoning or what a tool returned. Pass that link to
the user when the run starts. The viewer keeps running between runs; run `python lib/watch.py stop`
only when the user asks. `QWEN_WATCH_HOST` (e.g. your Tailscale address) and `QWEN_WATCH_PORT` move
the page off its local-only default so another machine can view it; `QWEN_WATCH=0` switches the page off.

## Steer a running agent

```bash
qwen-agent --send <run id> "check the retry path too"      # queues a note, prints its id
qwen-agent --send <run id> --now "stop; fix the test first"  # steer now: stops the running call, delivers at once
qwen-agent --send <id>/<unit> --wait 60 -f note.md          # queue and wait for the outcome
qwen-agent --notes <run id>                                  # what that agent received or missed
qwen-agent --ask <run id> "how far along are you?"           # side answer (0 answered · 10 no answer yet · 11 ended without answering)
qwen-agent --answer <id>/<unit> NOTE_ID                      # fetches the reply later, also after the run ended
```

A note reaches one running agent as a plain user message at its next model call; it keeps its context and work. `--now` loses
the running tool call (edits stay), `QWEN_STEER_MAX` (5) times per agent. A side copy that cannot act answers an `--ask`; the
agent normally never sees it, so send instructions as notes. ADDRESS is the 12-hex id the run's `watch:` line prints (sweep batch ids
are in each batch's `bNN/stderr.txt`); swarm/research units are `<id>/<unit>`. Options come before TEXT; `--` allows a text
starting with a dash. Exit 0 queued; `--wait` also prints `delivered at HH:MM:SS` (0), `still queued` (10), `undelivered: <reason>`
(11) or `deferred to the next round` (12); 2 usage, 3 unavailable. A note never grants anything and never ends a run early; at
most `QWEN_NOTE_MAX_PER_RUN` (20) per agent attempt are delivered. An until-done loop carries a missed note into the next
round's prompt; report.md lists its notes under `## Steering notes`. `QWEN_STREAM=0` creates no inbox: `--send`/`--ask` (and
`--next-ask`/`--amend` against such a loop) exit 3, and swarm units lose share/reply/ask_main (`reference/qwen-agent.md`).

An `--until-done` loop can ask the main session when a round fails, and it keeps looping while it
does. Run `qwen-agent --next-ask ID` in the background; on exit 0 it prints the claimed ask's
path — hand that file to a helper subagent on any model you pick. `--amend ID -f FILE` sends a
corrected task file. The recipe and the helper brief are in `reference/ask-main.md`.
Units of a running swarm or research run may ask too (not when fenced to search, the web or a browser), but a
question is only heard while a `--next-ask` is running: start it in the background first, or the unit is told to decide for itself (`reference/ask-main.md`).

## Running tests and reproduction tests

```bash
qwen-agent -r auditor --test -C <repo> "Does retry() handle a 503? Prove it with a test."
```

`--test` grants `qwen-test` (the project's configured test command, in a throwaway git
worktree) and nothing else, under `claude --restricted`; it refuses `-w`, `--all-tools`,
`--toolset`, `--read-only`, `-t/--tools` and any `--permission-mode`. The tests it runs are code that runs as
the user, so use it only on code you would run. The auditor may write ONLY
inside that worktree; files it writes come back under `## REPRO FILES` in the result,
for you or local-coder to adopt. That is why a `--test` run gets no implied sandbox
even under depth: the sandbox takes the reproduction test with it at exit (a typed
`--probe` still gets its shell). It needs `QWEN_TEST_CMD` in the config.

## Why does the code differ from the spec?

```bash
qwen-sweep --builder deviations --repo . --base <start> --arg spec=<spec.md>
```

Each changed file gets DEVIATION_EXPLAINED (a recorded reason, re-verified by re-running
its test), DRIFT_UNEXPLAINED (the real finding), MATCHES_SPEC or CANNOT_DETERMINE.
Reasons come from local-coder's decision log and this project's Claude Code transcripts.

## Batch: `qwen-sweep`

```bash
qwen-sweep --builder diff   --repo . --base main
qwen-sweep --builder files  --repo . --glob 'src/**/*.py'
qwen-sweep --builder claims --repo . --docs docs/issues --items list.json  # list.json: ["a.md", ...]
qwen-sweep --builder logs   --input big.log
qwen-sweep --builder history --repo . --arg files=src/a.py,src/b.py
```

| builder | one item is | asks |
|---|---|---|
| `diff` | a changed file in a range | what the change does, what contradicts its intent |
| `files` | a path from a glob | what the file does, demonstrable defects |
| `claims` | a document asserting things about code | a VERDICT per claim, with evidence |
| `logs` | a chunk of a large text | what is in it, what recurs |
| `history` | what this project's Claude Code transcripts (not git) recorded about a file (`--arg files=a,b`) | why it is the way it is |
| `deviations` | a changed file (`--arg spec=PATH`, implies `--test`) | does it differ from the spec, and is there a recorded reason |

Useful flags: `--dry-run` (build and report, dispatch nothing — always do this first on a
new sweep), `--resume` (skip batches that already passed), `-m NAME` (model for every
batch), `--arg KEY=VALUE` (builder settings, e.g. `test_dirs=test,spec` for `claims`).
Batch and item budgets scale to the model's context window automatically; override with
`--budget` / `--item-budget`.

`claims` understands most source languages, but its guard against citing a comment as
evidence is exact only for Python and approximate for C-family files.

**Items with no evidence are withheld, never dispatched**, and land in
`needs-human.txt` with a reason (the final summary lists them and prints the path). That is not a failure; it is the tool refusing to ask a
question it cannot answer. Measured: 42% of one real corpus.

`qwen-sweep` exits non-zero if any block was missing, unparseable, or flagged, and also
when nothing at all was audited — so it can gate a commit or a CI step.

## Reading the result

Read `reference/limits.md` before you act on a verdict. The short version:

- `APPEARS_FIXED` **requires a code line**. A docstring describing a fix is not evidence
  the fix landed; the collator flags favourable verdicts whose citations are prose.
- `STILL_PRESENT` is **not a disposition** — it says only that the named mechanism is
  unmoved at its named site.
- `CANNOT_DETERMINE` is a legitimate answer and usually an honest one.
- Success is judged by **content, not exit code**: an answer missing its expected blocks
  is a failure even at rc=0 (a tiny block-less body is the autocompact death signature).
  `qwen-sweep` checks every batch this way.

## Exit codes

`qwen-agent`: 0 ok · 2 usage · 3 preflight (server, model or key; the message says which)
· 4 API error from the server · 5 timeout · 6 empty result · 7 a tool call was denied ·
8 harness (claude or python missing, or unparseable output).

`qwen-sweep`: 0 every batch complete · 1 collation problems (missing blocks, prose
evidence) · 2 usage · 3 / 8 preflight, as above · 9 nothing audited (build failed, no
items, all withheld) · 10 another sweep holds the lock.

## Deeper

- `reference/sweep.md` — batch mechanics, the builder contract, writing a new builder.
- `reference/limits.md` — what this lane gets wrong, measured, and how to compensate.

If a qwen-agent or qwen-swarm run prints the "Claude settings changed" notice, relay it to the user verbatim.
