# Requirements, install and configuration

What the tools need from the machine, what `install.sh` does, where the config lives,
every `QWEN_*` variable the commands read, and the messages preflight prints when
something is off. `qwen-agent --help`, `qwen-swarm --help` and `qwen-deep-research --help`
are the authoritative texts; this page arranges the same facts for lookup.

## Requirements

| | |
|---|---|
| Claude Code CLI | `claude` on `PATH`, or `QWEN_CLAUDE_BIN` |
| A model server | serves the **Anthropic Messages API** at `/v1/messages`, and ideally lists models at `/v1/models` |
| bash | Linux, macOS (the stock bash 3.2 is fine), or **Git Bash** on Windows |
| Python 3.8+ | stdlib only; used to parse results, build sweeps and run the swarm engine (the test suite needs 3.10+) |
| curl >= 7.55, git | curl 7.55 is the floor because preflight hands its headers to curl on stdin (`-H @-`), so the key never appears on an argv; `git` for `qwen-sweep --builder diff`, for the throwaway worktrees `--test` uses, for `--until-done`'s clean-tree check, and for the sandbox copies a `qwen-swarm` workflow runs in |
| tmux | only for `qwen-cc` (interactive sessions); Windows has none: run `qwen-agent --interactive` in a terminal there |
| bwrap, socat | Linux only, and only to confine a swarm run's Bash units (debug's `prober`, optimize's `implementer`). Without them the units run with deny rules and scoped file grants only, and report.md ends with `bash not confined: sandbox probe failed: bwrap or socat missing` |
| internet | needed by the Claude calls if you turn any on (plan, advisor, rescue, confirm: they use your `claude` login), and by research (a search backend and pages to fetch): `qwen-deep-research`, `qwen-swarm research`, or a workflow with a `search` or `web` fence; and a browser's first run needs it too, for the `@playwright/mcp` npm package and the Playwright browser install it drives (`npx -y @playwright/mcp@0.0.83 --help` fetches the package, `npx playwright install chromium` the browser; [`qwen-agent.md`](qwen-agent.md) "Scripted UI suites"). No other fence adds a search or fetch tool, but a `browser` role drives a real browser, which opens whatever URL it is told to, and a `sandbox` agent's Bash has your network only where the host cannot confine it: a swarm Bash unit runs in Claude Code's Bash sandbox with no outbound network on Linux (with `bwrap` and `socat`) and macOS, and falls back to your shell, with your network, on Windows or when the probe fails (`bash not confined: <reason>`; [`messaging.md`](messaging.md), [`swarm.md`](swarm.md)) |

CI runs the whole suite on Linux, macOS (including `/bin/bash` 3.2) and Windows Git Bash.

### Model servers

Only the Messages API is strictly required. `/v1/models` lets the tools pick the model
and read its context window; without it, set `QWEN_MODEL`, `QWEN_CTX` and
`QWEN_PREFLIGHT=0`.

| what the tools read from `/v1/models` | used for |
|---|---|
| the model ids (`data[].id`, a bare list, or `models[].name`) | choosing the model; embedding/rerank models are ignored when picking |
| `max_model_len`, `context_length`, `max_context_length`, `loaded_context_length` or `max_input_tokens` | the context window, which sets autocompact and sweep budgets |

vLLM reports all of this. If your server does not report a window, preflight says so:
set `QWEN_CTX` to the window the server actually runs with (not the model's training
length), or long runs can overflow it. For serving Qwen on vLLM specifically, and the
chat-template change that keeps the prefix cache warm, see [`vllm.md`](vllm.md).

## Install

```bash
git clone https://github.com/chuang44-tiff/qwen-local-auditor.git
cd qwen-local-auditor
./install.sh
```

`install.sh`:

- symlinks the six skills (`local-agent`, `local-coder`, `local-auditor`, `local-sweep`,
  `local-deep-research`, `local-swarm`) into `~/.claude/skills/` (or
  `$CLAUDE_CONFIG_DIR/skills/`), so `git pull` updates them; the skills install together,
  and an incomplete checkout is refused;
- writes `qwen-agent`, `qwen-cc`, `qwen-deep-research`, `qwen-sweep`, `qwen-swarm` and
  `qwen-test` into `~/.local/bin` (keep that on `PATH`; it warns when it is not). Each is
  a forwarder that execs the script inside the installed `local-auditor` skill, so the
  commands and the skill cannot drift apart;
- copies `config.example` to `~/.config/qwen-agent/config` (or
  `$XDG_CONFIG_HOME/qwen-agent/config`) **once**, and never overwrites it;
- runs `qwen-agent --preflight-only` at the end when the config has been edited; with an
  untouched config it prints the next step instead. Exit 3 from that preflight means the
  server check failed (start the server, or fix `QWEN_BASE_URL` / `QWEN_MODEL` /
  `QWEN_API_KEY`); exit 8 means Claude Code or Python 3.8+ is missing (install them, or set
  `QWEN_CLAUDE_BIN` / `QWEN_PYTHON`).

| option | effect |
|---|---|
| `--no-preflight` | skip the server/python/claude checks |
| `--force` | replace a non-symlink skill directory instead of moving it aside to `NAME.bak-<UTC timestamp>` |
| `--uninstall` | remove the six skills and the six commands; keeps your config and past sweep runs |

Then point the config at your server and check it:

```bash
$EDITOR ~/.config/qwen-agent/config     # QWEN_BASE_URL, and QWEN_MODEL if it serves several
qwen-agent --preflight-only             # exit 0 = server up, model served, python and claude run
```

Upgrade with `git pull`. Re-run `./install.sh` only if it copied the skills (Windows,
below).

**Windows (Git Bash).** A real symlink needs Developer Mode or an elevated shell. Without
one, `install.sh` copies the skills instead and says so (the copy carries an
`.installed-copy` marker so a later run or `--uninstall` knows it is the installer's);
re-run it after each `git pull`. The skills go to `%USERPROFILE%\.claude`, where the native
`claude` looks, even if Git Bash's `$HOME` differs. If `python3` is the Microsoft Store
stub, set `QWEN_PYTHON=python` in the config: interpreters are tested by running them, not
by finding them on `PATH`. Write `QWEN_TEST_CMD` with forward slashes
(`C:/Python312/python.exe -m pytest`): it is split like a POSIX shell line, which eats
backslashes.

**macOS.** No GNU `timeout` is needed; a built-in watchdog enforces `--timeout` when
neither `timeout` nor `gtimeout` is installed.

## The config file

`$QWEN_CONFIG`, default `$XDG_CONFIG_HOME/qwen-agent/config` (else
`~/.config/qwen-agent/config`). Every command sources it as shell before applying its
defaults, so it is the place for the per-machine endpoint. Every value in `config.example`
is written as `${VAR:-...}`, which is what lets an environment variable or a command-line
flag still win:

```bash
QWEN_BASE_URL="${QWEN_BASE_URL:-http://192.0.2.10:8000}"   # no /v1 suffix
QWEN_MODEL="${QWEN_MODEL:-my-served-model}"               # only when several are served
QWEN_PYTHON="${QWEN_PYTHON:-python}"
```

Precedence, highest first: flags, then the environment, then the config file, then the
built-in defaults. The one exception is the four Claude settings below: only the config file
(or a typed flag, for one run) can turn a call on, and an exported variable of the same name
is ignored.

## Environment variables

### Endpoint, model and run limits (`qwen-agent`, inherited by every other command)

| variable | default | meaning |
|---|---|---|
| `QWEN_BASE_URL` | `http://127.0.0.1:8000` | server base URL, no `/v1` (`-b`) |
| `QWEN_MODEL` | the only served model | required when the server serves several (`-m`) |
| `QWEN_API_KEY` | `dummy` | sent as the auth token, and on the preflight request |
| `QWEN_CTX` | read from `/v1/models` | context window (`--ctx`) |
| `QWEN_AUTOCOMPACT` | 3/4 of the window | compact-and-continue point, passed as `claude --autocompact`: `auto`, or 100000-1000000 and below the window; keeps long runs off the server's hard limit (a 400 that kills the run). `--no-autocompact` omits the flag |
| `QWEN_EFFORT` | `medium` | passed to `claude --effort` (`-e`); `default` omits the flag. The level is also set as `CLAUDE_CODE_EFFORT_LEVEL` in the child, so Claude Code's internal calls use it too |
| `QWEN_EFFORT_ALLOWED` | *(any)* | e.g. `low medium xhigh` when a chat template rejects other levels; a level outside the list is refused before any model call (exit 2) |
| `QWEN_TIMEOUT` | `3600` under depth, `1800` with `--shallow` | wall-clock seconds per call (`--timeout`); `0` is refused, `--no-timeout` really removes the limit |
| `QWEN_DEPTH` | `deep` | `deep`: every direct run gets the depth switches that fit it (see [`qwen-agent.md`](qwen-agent.md#depth-the-default)); `shallow` = `--shallow`, one read-only call. Any other value: exit 2 |
| `QWEN_TIMEOUT_BIN` | GNU `timeout`, else `gtimeout`, else the watchdog | pins a timeout binary; `none` forces the built-in watchdog |
| `QWEN_PREFLIGHT` | `1` | `0` skips the `/v1/models` check (`QWEN_MODEL` is then required) |
| `QWEN_AUTO_MODEL` | `0` | `1` = `--auto-model`: if the configured model is not served but exactly one other is, use that |
| `QWEN_WEB` | `0` | `1` = `--web`: adds `WebFetch` (never `WebSearch`) |
| `QWEN_SUBAGENTS` | `0` | `1` = `--subagents`: adds the `Task` tool. Depth turns `Task` on by itself (with `--subagents-push`); set it for a `--shallow` run |
| `QWEN_SETTING_SOURCES` | *(claude's)* | passed to `claude --setting-sources`, e.g. `project,local`, so personal `~/.claude` settings cannot change results. Not passed under `--test` (`--restricted` already ignores settings files) |
| `QWEN_CUSTOM_HEADERS` | | passed to claude as `ANTHROPIC_CUSTOM_HEADERS` (gateways) |
| `QWEN_PYTHON` | first of `python3`, `python` that runs | Python 3.8+ for result parsing, probed by execution |
| `QWEN_CLAUDE_BIN` | `claude` | the Claude Code executable |
| `QWEN_EXEC_RETRY_BACKOFF` | `10 30` | seconds before each retry when `claude` is missing at startup or could not be executed (exit 126/127), typically an update replacing it; one retry per number, empty for none |
| `QWEN_CLAUDE_PROBE` | *(on)* | `off` skips the pre-call availability probe in `wf.claude_check` (`claude auth status` + one HTTPS HEAD, ~0.2 s, no tokens): for tests, or a network the probe gets wrong |
| `QWEN_CLAUDE_PROBE_URL` | `https://api.anthropic.com/` | where the probe's HTTPS HEAD goes; any HTTP answer counts as reachable |
| `QWEN_ROLE_DIR` | | your own roles as `NAME.md` or `NAME.txt`, outside the clone |
| `QWEN_OUTDIR` | the current directory | where `-w` puts generated output files. A `--probe --write` patch with no `-o` goes here only when you set it; unset, it goes to the probe directory |
| `QWEN_PROBE_DIR` | `$XDG_CACHE_HOME/qwen-agent/probes` (else `~/.cache/qwen-agent/probes`) | where `--probe` sandboxes, and the default patch, live; relative to the caller's directory; may not be inside the tree being copied |
| `QWEN_BROWSER_DIR` | `$XDG_CACHE_HOME/qwen-agent/browser` (else `~/.cache/qwen-agent/browser`) | where `--browser` run folders (screenshots, page snapshots, the MCP config) go; relative to the caller's directory |
| `QWEN_PLAYWRIGHT_MCP` | `npx -y --prefer-offline @playwright/mcp@0.0.83` (`cmd /c ...` on Git Bash) | the browser MCP server command `--browser` writes into its config; split on whitespace, no globbing |
| `QWEN_PLAYWRIGHT_NODE_PATH` | the npx cache | a `node_modules` directory holding `playwright`, for `--record` and `--replay` |
| `QWEN_REPLAY_BASE` | the recorded suite's base URL | the URL a replayed script opens; set by `--replay --base` |
| `QWEN_CONFIG` | `$XDG_CONFIG_HOME/qwen-agent/config` | the config file itself |

The child process never inherits the parent Claude Code session's control channel, its
provider routing (Bedrock, Vertex, Foundry), `ANTHROPIC_API_KEY`, custom headers or model
overrides: every model alias is pointed at the served model.

### Claude calls (all off unless the config file sets them)

| variable | default | meaning |
|---|---|---|
| `QWEN_PLAN` | off | model (or `off`): review the plan once before the first file edit of a run that can write. Config file only; `--plan MODEL` overrides it for one run |
| `QWEN_ADVISOR` | off | model (or `off`): the agent's `ask` tool. Config file only; `--advisor MODEL` / `--advisor off` overrides it for one run |
| `QWEN_RESCUE` | off | model (or `off`): after a failing `--until-done` round that another round follows. Skipped on a single run. Config file only; `--rescue MODEL` overrides |
| `QWEN_CONFIRM` | `local` | `qwen-swarm ui-test` double-check: a model, `local`, `none`, or `off` (= `local`). Config file, or a typed `--set confirm=...`; a workflow preset cannot enable Claude |
| `QWEN_CLAUDE_TOOLS` | on | `0` (config or environment) takes the read tools (Read, Grep, Glob) away from plan, advisor and rescue calls; confirm's tools are unchanged |
| `QWEN_ADVISOR_MAX_CALLS` | `4` | the agent's ask budget per run; `0` is refused (use `--advisor off`) |
| `QWEN_ADVISOR_TIMEOUT` | `600` | seconds per plan, advisor or rescue call (`0` = default); the `qwen-swarm ui-test` confirm check keeps its own fixed 600 s per call, which this variable does not reach |
| `QWEN_ADVISOR_CLAUDE` | `QWEN_CLAUDE_BIN` | the claude executable these calls run |
| `QWEN_ADVISOR_TOOLS` | *(default scope)* | bench-only: a comma list scoping the advisor's read tools; empty means the default |
| `QWEN_NO_NOTICE` | | `1` suppresses the one-time notice about these settings, shown on the first run |

Sweeps, swarms and deep research follow the same config. `--show-claude` (on `qwen-agent`
and `qwen-swarm`) prints the effective settings and exits. A model name uses
`[A-Za-z0-9._:-]`. What leaves the machine for each call: [`SECURITY.md`](../../../SECURITY.md)
and [`limits.md`](limits.md#claude-calls).

### Tests and coding loops (`--test`, `qwen-test`, `--until-done`)

| variable | default | meaning |
|---|---|---|
| `QWEN_TEST_CMD` | *(unset; required by `--test`)* | the test command `qwen-test` runs; the model only picks which tests |
| `QWEN_TEST_TIMEOUT` | `600` | seconds per `qwen-test` run; must be positive |
| `QWEN_TEST_MAX_BYTES` | `20000` | cap on the test output returned to the model |
| `QWEN_AGENT_STATE` | `$XDG_CACHE_HOME/qwen-agent/runs` | `--until-done` run state and reports; must be outside the repo |

See [`coding.md`](coding.md) for how these are used.

### Team (`qwen-agent --team`)

Each knob reads as its flag first, then its config variable, then the built-in
default. Durations take `s`/`m`/`h` suffixes the way `parse_duration` reads them
(`45m`, `2h`; a bare number is seconds). `0` takes a limit off only for
`--wall-time` and `--budget-tokens`: `--turn-timeout 0` means the default 1800.
`--judge-timeout` must be at least 1 second.
The wall time is soft: it stops the run only at a round boundary.

| flag | config key | default | meaning |
|---|---|---|---|
| `--max-rounds` | `QWEN_TEAM_MAX_ROUNDS` | 8 | coder rounds per part before the part stops (exit 11) |
| `--repair-cap` | `QWEN_TEAM_REPAIR_CAP` | 3 | repair generations in the merge before integration stops (exit 15) |
| `--budget-tokens` | `QWEN_TEAM_BUDGET_TOKENS` | 0 (off) | stop when all agent calls together spend this many input + output tokens |
| `--wall-time` | `QWEN_TEAM_WALL_TIME` | 28800 (8 h) | soft wall clock for the run; 0 turns it off |
| `--seats` | `QWEN_TEAM_SEATS` | 5 (2..5) | concurrent agents: `seats - 1` coder slots and one reserved judge seat |
| `--judge-timeout` | `QWEN_TEAM_JUDGE_TIMEOUT` | 1200 (min 1) | seconds per judge turn |
| `--judge-candidates` | `QWEN_TEAM_JUDGE_CANDIDATES` | 3 (min 1) | candidate tests admitted per judge turn (the first by file name) |
| `--turn-timeout` | `QWEN_TEAM_TURN_TIMEOUT` | 0 | seconds per coder turn; 0 uses the launcher default of 1800 |
| `--reuse` | `QWEN_TEAM_REUSE` | on | `on`: builders resume their session between rounds; `off`: every turn starts fresh (`on`/`off`) |
| `--context-ceiling` | `QWEN_TEAM_CONTEXT_CEILING` | 128000 | tokens at which a resume becomes a fresh start with a hand-off |
| `--roles` | none | off | run the role team (coders plus auditor, debugger and rescue roles) instead of the plain build team; a bare flag |
| `--rescue MODEL` | none | none | cloud model the role team calls for a stuck part (with `--roles`); rescue is off unless a model is given |
| `--audit-cap` | `QWEN_TEAM_AUDIT_CAP` | 2 (min 0) | role team: total auditor rejections per part per reopen epoch, never reset by a failing round; 0 = auditor off |
| `--stuck-after` | `QWEN_TEAM_STUCK_AFTER` | 2 (min 1) | role team: consecutive checked rounds failing the same check id |
| `--debug-episodes` | `QWEN_TEAM_DEBUG_EPISODES` | 2 (min 0) | role team: total debugger episodes per part |
| `--budget-seconds` | `QWEN_TEAM_BUDGET_SECONDS` | 0 (off) | the build phase is hard-stopped at expiry (live agents killed, run ends partial, exit 11), with or without `--roles`; with `--roles` the finish also checks it between repairs (seconds, or `30m`, `2h`) |
| `--rescue-cap` | `QWEN_TEAM_RESCUE_CAP` | 0 = unlimited (min 0) | role team: run-wide rescue cap; at most 1 per part either way |

The per-check and per-judge-run timeout is `QWEN_TEST_TIMEOUT` (600), shared with
the coding loops; there is no team flag for it. See [`team.md`](team.md).

### Sweeps (`qwen-sweep`)

| variable | default | meaning |
|---|---|---|
| `QWEN_SWEEP_CACHE` | `$XDG_CACHE_HOME/qwen-sweep`, else `~/.cache/qwen-sweep` | where sweep runs are kept, grouped per repo; never inside the repo under audit |
| `QWEN_BRIEF_DIR` | | your own sweep briefs as `NAME.md`, selected with `--brief NAME` |
| `QWEN_TRANSCRIPT_DIR` | the project's folder under the Claude config dir | where the `history` and `deviations` builders read Claude Code transcripts |

See [`sweep.md`](sweep.md).

### Deep research (`qwen-deep-research`)

`QWEN_SEARCH_URL` (SearXNG), `QWEN_SEARCH_KEY` (Brave), `QWEN_SEARCH_BACKEND`,
`QWEN_SEARCH_BRAVE_URL`, and the `QWEN_DR_*` defaults for its flags (`MAX_AGENTS`,
`MAX_ITEMS`, `SEATS`, `WEB_SEATS`, `TIMEOUT`, `RETRIES`, `HOURS`, `MAX_UNIT_SECONDS`,
`BACKOFF`) all go in the same config file. They are documented with the flags they back in
[`deep-research.md`](deep-research.md). The `QWEN_DR_` defaults apply to `qwen-swarm`'s
`research` workflow too, but a `QWEN_SWARM_` name of the same suffix wins there.

### Swarms (`qwen-swarm`)

| variable | default | meaning |
|---|---|---|
| `QWEN_SWARM_MAX_AGENTS`, `_MAX_ITEMS`, `_SEATS`, `_WEB_SEATS` | 8, 10, 4, `--seats` | defaults for the flags of the same names (the flags are in [`swarm.md`](swarm.md)) |
| `QWEN_SWARM_TIMEOUT`, `_RETRIES`, `_HOURS` | the depth preset's | defaults for `--timeout` (the per-item budget), `--retries` and `--hours` |
| `QWEN_SWARM_MAX_UNIT_SECONDS` | 14400 | the cap on one unit's timeout, retry doublings included; below 1 or non-numeric is a usage error (exit 2) |
| `QWEN_SWARM_BACKOFF` | 30 | seconds before re-spawning an agent after a server error (exit 3 or 4) |
| `QWEN_SWARM_SKIP_SEARCH_CHECK` | `0` | `1` skips the search half of the preflight, so a run of a search-using workflow and `--preflight WORKFLOW` check the model only and never probe the backend (`qwen-deep-research --check` is that preflight and is skipped too; a `qwen-swarm --check WORKFLOW` runs no preflight at all, set or not — it only dry-runs against fake agents. Test hook; `QWEN_DR_SKIP_SEARCH_CHECK` is the same on a research run) |
| `QWEN_SWARM_AGENT_OVERRIDE` | | a stand-in for `bash qwen-agent.sh` as the agent command, split on spaces (test hook) |
| `QWEN_SWARM_BASH` | set by `qwen-swarm.sh` to the bash that started it | the shell `wf.steps.run_cmd` uses in a sandbox: pins Git Bash on Windows instead of whatever a native interpreter finds on `PATH` |

The `QWEN_SEARCH_*` variables above are what a workflow with a `search` or `web` fence
searches through.

A swarm's Bash units are confined only when the run folder is outside the system temp folder (`TMPDIR`):
the Bash sandbox always lets a unit write there. A run folder under it, Windows, or a missing
`bwrap`/`socat` leaves the units with deny rules and scoped file grants only; the run prints
`swarm: bash not confined: <reason>` on stderr, and report.md closes with `bash not confined: <reason>`.
A confined unit whose private temp folder cannot be made is dropped, never run unconfined.

### Messaging (`qwen-agent`, `qwen-swarm`, `--until-done`)

| variable | default | meaning |
|---|---|---|
| `QWEN_STREAM` | `1` | `0` turns messaging off: no inbox, no `share`/`reply`/`ask_main` tools, no `asks/` folder (so `--send`/`--ask` and `--next-ask`/`--amend` exit 3 against such a run) |
| `QWEN_NOTE_MAX_PER_RUN` | `20` | notes delivered to one agent attempt, all kinds together; later notes are swept as `undelivered: cap` |
| `QWEN_SIDE_ASK` | `1` | an `--ask` is answered by a side copy of the agent's session; `0` sends the question to the agent instead |
| `QWEN_SIDE_ASK_TIMEOUT` | `120` | seconds one side answer may take; also the total time side answers may hold a finished run open |
| `QWEN_SIDE_ASK_MAX` | `2` | side copies running at once for one agent, at least 1; more asks wait |
| `QWEN_STEER_MAX` | `5` | urgent notes (`--send --now`, Steer now) one agent takes, clamped 0..20; `0` turns steer now off |
| `QWEN_STEER_TIMEOUT` | `15` | seconds to wait for claude to answer an interrupt, and then for the stopped turn to end, before the note goes as an ordinary one; the same value decides when a note left unread after an interrupt is sent again or given up |
| `QWEN_SHARE_MAX` | `3` | findings one unit may share per phase, clamped 0..5, a non-integer means 3 |
| `QWEN_SHARE_IN_MAX` | `10` | share notes one unit receives per attempt, clamped 0..15, a non-integer means 10 |
| `QWEN_ASK_MAIN_MAX` | `5` | questions from agents admitted per run, clamped 0..20; later ones are dropped and the agent decides for itself |
| `QWEN_ASK_LEASE` | `600` | seconds a `--next-ask` lease holds without a refresh, 60..3600; a bad value warns once and uses 600 |

Details: [`messaging.md`](messaging.md), [`ask-main.md`](ask-main.md).

### Watch page (every command)

Each run prints `watch: <url>` on stderr, which links to a live page of that run. Open it on
localhost and you can message agents from it as-is: no key, no passcode, nothing to run first.
The page shows:
- each agent's role, state and time used;
- the tool the agent is on, with a trimmed input;
- its context use;
- for `--until-done`, the round and the checklist.

The page never shows tool output, transcripts or model reasoning; a `qwen-agent` run's title is its
role plus the first 60 characters of the prompt (with `-f FILE`, a one-line reading of the file
plus its name). One viewer process
serves every run and keeps running between runs. `python lib/watch.py stop` ends it, and
`python lib/watch.py dismiss <id>` clears a finished run's card.

#### Messaging agents from the page

On localhost the page sends out of the box: click an agent, type, send. The key -- a
PASSCODE, three groups of four like `k7m2-9qxp-4tfh` -- is only for a viewer bound to a
routable address (`QWEN_WATCH_HOST`): there the page asks the viewer to type it once per
browser. Ask the Claude session that started the run for it: `qwen-agent --watch-passcode`
prints it (making one when there is none). The passcode lives in `send-key` in the watch
folder (mode 0600); `python lib/watch.py key --rotate` replaces it, and every old copy of it
dies at once. The send link still works too -- `python lib/watch.py url --send
[ID]` prints it with the passcode in the part after `#`, which the browser never sends to
the server; the page keeps it for the tab, removes it from the address bar, and treats it
as the typed passcode's equal.

Clicking an agent (in the office at the top of the page, or its row's Messages
button) opens its thread: notes and asks you or the main session sent, with their delivery state;
the agent's replies; shared findings sent and received; and its questions to the main session.
Below it is one box, a mode dropdown and one button that names the action. **Ask** (the default):
a side copy of the agent's session answers, the agent keeps working and normally does not see it, and the
thread marks the reply as a side answer. **Note** (**Send note**): the agent reads it at its next
model call and keeps going. **Steer now** (**Stop & steer**): stops what the agent is doing and
hands it the note; the option shows how many are left. The dropdown goes back to Ask after each
successful send, and Ctrl/Cmd+Enter sends the selected mode. An open
question shows its options; picking one or writing your own answer sends it as the answer. Only
the first answer to a question goes: if the main session answered first, the page says
`already answered by main at HH:MM`.

Until a passcode is proven (or the page is on localhost) it stays read-only: the office and the
flags show, but no message text, no thread and no send box. A wrong passcode costs only the
form's "That passcode did not work." line -- type it again and the tab remembers.

A note from the page is an ordinary note from main: the agent cannot tell it from
`qwen-agent --send`. `qwen-agent --notes ADDRESS` marks it `(page)`, and every page action adds
one line (time, action, address, note id, length; never the text) to `page-actions.jsonl` in the
watch folder.

Safety: the keyless path holds only when the connection's own address AND the `Host` header are
both loopback -- a page that resolves your name to 127.0.0.1 names its own domain in `Host` and
is refused -- and `QWEN_WATCH_KEY=always` closes even that. A POST elsewhere needs the passcode
in the `X-Qwen-Watch-Key` header, a same-host `Origin` when the browser sends one, a JSON body up
to 64 KiB, and the viewer accepts at most 30 POSTs a minute. If `QWEN_WATCH_HOST` binds a routable
address, anyone who has the passcode can message your agents.

A finished agent keeps its thread to read but has no send box; an agent started with
`QWEN_STREAM=0` has neither.

The page counts the REAL Claude calls — the `claude -p` runs on your own claude login (the
advisor's ask/plan/rescue calls and swarm claude-checks), not local Qwen sessions: each
running run's card shows that run's own calls and cost in its line ("2 Claude calls, $0.12"),
and the run page lists them by role. There is no page-wide list of totals. Each call appends
one line to `$XDG_CACHE_HOME/qwen-agent/claude-calls.jsonl` (falls back to `~/.cache`) holding
only the when, the kind, the call name, the qla role, the model, the reported cost and
seconds, whether it succeeded, and the run's watch id. It holds no prompt, question, answer,
item text or file path. Run history would otherwise disappear with the pruned run folders;
the ledger keeps the counts. Delete the file and the counts start from zero — nothing else
reads or needs it.

| variable | default | meaning |
|---|---|---|
| `QWEN_WATCH` | `1` | `0` switches the page off: no registration, no activity hook, no viewer |
| `QWEN_WATCH_HOST` | `127.0.0.1` | the address the viewer binds. It can be a comma-separated list, all served on one port, and the link names the first. Set a routable address only if the page should be reachable from another machine, e.g. a VPN address |
| `QWEN_WATCH_PORT` | `8790` | the viewer's port |
| `QWEN_WATCH_KEY` | `local` | `local`: a page reached over the loopback whose `Host` names the loopback needs no passcode at all. `always` — or any other value — makes every viewer take the passcode again |
| `QWEN_WATCH_NOSERVE` | | `1` registers runs but never starts a viewer (tests, or a viewer you run yourself) |

## Troubleshooting

| message | fix |
|---|---|
| `cannot reach …/v1/models` | the server is down or `QWEN_BASE_URL` is wrong |
| `…/v1/models answered 404` | remove a trailing `/v1` from `QWEN_BASE_URL`; or, if the server has no listing, set `QWEN_MODEL`, `QWEN_CTX` and `QWEN_PREFLIGHT=0` |
| `answered 401` / `403` | set `QWEN_API_KEY`; if a key was sent, the message says it was refused: replace the key |
| `several models are served` | set `QWEN_MODEL` (or pass `-m`) |
| `the server does not report a context window` | set `QWEN_CTX` |
| exit 2 `effort '…' is not accepted` | your `QWEN_EFFORT_ALLOWED` list refused it; pick a listed level |
| exit 8 `claude binary not found` / `no working Python 3.8+` | install Claude Code / Python, or set `QWEN_CLAUDE_BIN` / `QWEN_PYTHON`; a claude that is only briefly absent (an update) is waited for first, see `QWEN_EXEC_RETRY_BACKOFF` |
| exit 8 `claude binary could not be executed (exit N)` | `claude` was not executable on every try, usually an update replacing it; rerun when the update is done (a swarm: `--resume RUN_DIR` reruns only the dropped agents) |
| API error 400 mid-run | often an effort level the chat template rejects: set `QWEN_EFFORT_ALLOWED`, or `QWEN_EFFORT=default` |
| `qwen-sweep` exit 9, `nothing to audit` | the glob matched nothing, the ref is wrong, or every item was withheld; see `needs-human.txt` |
| a sweep batch keeps failing | read that batch's `stderr.txt`; the last lines are also printed in the sweep output |
| `qwen-test: no test command configured` | set `QWEN_TEST_CMD` in the config |
| `qwen-deep-research --check` fails with `search:` | no search backend is configured; see [`deep-research.md`](deep-research.md) |
| near-zero prefix-cache hits on vLLM | see [`vllm.md`](vllm.md) |
