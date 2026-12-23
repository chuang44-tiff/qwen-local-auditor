# qwen-local-auditor

Claude Code, driving a model you serve yourself. `qwen-agent` starts a separate, headless
Claude Code process pointed at your own server (vLLM serving Qwen, or anything that speaks
the Anthropic Messages API), fenced so that by default it never writes your files. It runs
on your own GPU at no API cost, and only the research commands (and the optional Claude calls
below, which are off until you turn them on) need the internet. The
"qwen" in the name is historical; any model works.

It is for people who already use Claude Code and have a machine serving a model: keep the
frontier tokens for the hard parts and hand the rest to the local model through six commands.

- `qwen-agent`: one question, one headless session, one answer.
- `qwen-sweep`: the same question over many files, a diff, a set of documents or a large log.
- `qwen-test`: your test command in a throwaway git worktree, the one shell command a `--test` run is granted.
- `qwen-cc`: an interactive session in tmux that Claude Code can read, type into and stop.
- `qwen-deep-research`: local sessions research a question on the web and write a cited report.
- `qwen-swarm`: a workflow (built-in `research`, `debug`, `ui-test` or `optimize`, or your own) run by many local agents in rounds, often overnight.

Six skills (`local-agent` routes; `local-auditor`, `local-sweep`, `local-coder`,
`local-deep-research` and `local-swarm` do the work) teach your Claude Code session when
and how to use them, so "have the local model review this" is enough.

## Requirements

- Claude Code (`claude` on `PATH`) and a server that serves the Anthropic Messages API at
  `/v1/messages`. vLLM does, and also lists models at `/v1/models`, which the tools use to
  pick the model and read its context window.
- bash (Linux, macOS, or Git Bash on Windows), Python 3.8+ (standard library only; CI exercises 3.10 and 3.12), curl >= 7.55, git.
- Pillow (`pip install pillow`) for `--desktop` only (screenshots).
- tmux for `qwen-cc`. A search backend (SearXNG or a Brave key) is needed only by research
  (`qwen-deep-research`, or a `qwen-swarm` workflow whose roles have a `search` or `web`
  fence). Nothing else asks for one, and no other fence adds a search or fetch tool; a swarm
  `browser` agent drives a real browser, which opens whatever URL it is told to, and a swarm
  `sandbox` agent does have a shell, and that shell is yours.

Servers without `/v1/models`, Windows and macOS notes:
[reference/configuration.md](skill/local-auditor/reference/configuration.md).

## Install

```bash
git clone https://github.com/chuang44-tiff/qwen-local-auditor.git
cd qwen-local-auditor
./install.sh
```

This symlinks the six skills into `~/.claude/skills/`, writes the six commands into
`~/.local/bin` (keep it on `PATH`) and copies `config.example` to
`~/.config/qwen-agent/config` once, never overwriting it. Point the config at your server
and check it:

```bash
$EDITOR ~/.config/qwen-agent/config   # QWEN_BASE_URL, and QWEN_MODEL if it serves several
qwen-agent --preflight-only           # exit 0 = server up, model served, python and claude run
```

`git pull` upgrades; `./install.sh --uninstall` removes the skills and commands and keeps
the config. Preflight names what is wrong ([troubleshooting](skill/local-auditor/reference/configuration.md#troubleshooting)).

## Try it

A second opinion, scoped tightly with `-C` and asked for extraction, not judgment:

```bash
qwen-agent -r auditor -C ./src "Which functions here write to disk? Cite path:line."
```

The same question over every file in a diff, and a coding task looped until the checklist
in `task.md` passes:

```bash
qwen-sweep --builder diff --repo . --base main --dry-run   # drop --dry-run to run it
qwen-agent --until-done task.md -C . --max-rounds 6
```

Every run prints a `watch:` link to a live page on `127.0.0.1:8790`.
- **What it shows:** one card per run, and one small robot per agent with its state, its time bar, the tool it is on and its context use. A coder loop also shows its rounds and checklist.
- **What it never shows:** tool output, prompts or transcripts.
- **Setup:** the page needs nothing installed beyond Python, and `QWEN_WATCH=0` turns it off. [configuration.md](skill/local-auditor/reference/configuration.md#watch-page-every-command) covers the settings.

A running agent can be steered without stopping it: `qwen-agent --send <id> "use underscores, not hyphens"` delivers a note at its next model call, and `--notes <id>` lists what it received ([qwen-agent.md](skill/local-auditor/reference/qwen-agent.md#steer-a-running-agent)).

`--help` on any command is its complete flag reference; `--test`, `qwen-cc`, research and
swarms are on the reference pages below.

## Safety

Everything runs on your machine against your server (unless you turn on the optional Claude
calls below); the child process does not inherit
your session's API key, provider routing or model overrides from the environment (one known
gap: an `env.ANTHROPIC_BASE_URL` in a Claude Code settings file can still redirect it; a fix
that pins the endpoint is planned). **Depth is the default:** a bare `qwen-agent` run never writes
your files, but inside a git repo it gets a shell, Edit/Write and subagents in a throwaway
sandbox copy of your tree, then reviews its own answer; the timeout is 3600 s. The copy
is not a jail: the shell runs as you, with your network. `--shallow` (or `--read-only`)
keeps the strict fence, `Read,Glob,Grep`; editing, shell, web and subagents are then each
a separate flag, and any run that can modify files or run a shell prints a warning.

Some modes act on real things. `--test` grants one command, `qwen-test`, but the tests it
runs are your repository's code running as you. `--browser` (also `--headed`,
`--browser-eval`, `--scenarios`, `-r tester`) is a real browser that opens whatever URL it
is told to; `--web` adds `WebFetch` and nothing else. `--record` and `--replay` run
model-written JavaScript with node, as you, unsandboxed: replay only folders you recorded
or have read. `--desktop APP` drives one native application (Windows, macOS, Linux X11)
with real mouse and keyboard input on your desktop, unsandboxed; its Bash is fenced to one
command, `qla-desktop`. Research goes online on purpose. A swarm never writes its `--target`; its
`sandbox` role works in a throwaway clone, again a copy and not a jail. The fence at a
glance, and the measured failure modes: [reference/limits.md](skill/local-auditor/reference/limits.md).

**Optional Claude calls (all off on a fresh install).** The local model can ask Claude for
help at four points, through your own `claude` login. Each is a setting, a model name or
`off`, and only your config file turns one on (`~/.config/qwen-agent/config`; an exported
variable is ignored):

| setting | what it does |
|---|---|
| `QWEN_PLAN` (`--plan MODEL`) | reviews the plan once, before the first file edit |
| `QWEN_ADVISOR` (`--advisor MODEL`) | gives the agent an `ask` tool, at most 4 questions per run (`QWEN_ADVISOR_MAX_CALLS`; `0` is refused, use `--advisor off`) |
| `QWEN_RESCUE` (`--rescue MODEL`) | after a failing `--until-done` round, asks what went wrong and puts the advice in the next round |
| `QWEN_CONFIRM` | `qwen-swarm ui-test` double-checks each FAIL/BLOCKED row: a model, or `local` (the default) or `none` |

A typed flag overrides the config for one run, in both directions (`--advisor off`). A
config value that cannot apply to a run (a rescue on a single run, a plan on a read-only
run) is skipped and shown on the `claude:` stderr line; a typed one is a usage error.
`--show-claude` prints what a command would use and exits without running anything. Sweeps,
swarms and deep research follow the same config, and a swarm can set it per role with
`--claude ROLE:advisor=MODEL`. Plan, advisor and rescue calls get Claude's read tools
(Read, Grep, Glob) on your repository; `QWEN_CLAUDE_TOOLS=0` removes them.

What leaves your machine when a call is on: for plan, a digest of the session's messages and
tool trail (no thinking) and the task; for advisor, the questions, their context and the
files the session attaches; for rescue, the failing output, the round's diff and the task;
for confirm, the tester's evidence, screenshots and a browser on the app's URL. For plan,
advisor and rescue, any repository file Claude chooses to read with its read tools leaves too.
Each call is logged on your machine: `--until-done` runs write `claude-calls.jsonl` in the run folder, single runs (and swarm units) write `advisor-<stamp>-<pid>.md` / `plan-<stamp>-<pid>.md` in `QWEN_OUTDIR` or `~/.cache/qwen-agent/advisor/`, and ui-test's confirm pass writes `RUN/claude/calls.jsonl`. The idea comes from Claude's own
[advisor tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool),
where a cheaper executor consults a stronger model at decision points. If you turn Claude
on, turn on plan and advisor: on 30 hard exercises they cut the rounds needed to pass from
2.87 to 2.13 for about $0.16 of Claude per exercise.
**Recommended model for both: Opus 5.5** (`--plan claude-opus-5-5 --advisor claude-opus-5-5`, or the same names in the
config). On 30 public exercises, runs with 5.5 took fewer rounds than runs with 5.6: 1.99 against 2.45 with Qwen3.8
Flash-Next as the coder, 2.01 against 2.80 with Muse Glimmer. Part of that may be Claude knowing the exercises, so
expect less on private code ([comparison](bench/hard30/PLANNER.md)). `opus` picks your Claude Code's current Opus, so type the full
name. Rescue was mixed, added nothing on top of
them and cost the most, so we leave it off
([benchmark](skill/local-auditor/reference/benchmark.md#results),
[details](skill/local-auditor/reference/qwen-agent.md#advisor---advisor-model-experimental)).

## Benchmark

Which Claude calls are worth turning on: the 30 Aider polyglot exercises the local model
(Qwen3.8-Flash-Next) failed most often, up to six rounds under `--until-done`, 5 to 10 full
passes per setup, Claude Opus with read tools on. Every Qwen setup solved 96-99% of the
exercises; Claude changed how fast. Mean rounds to pass: Qwen alone 2.87, plan 2.41 ($0.09
of Claude per exercise), plan + advisor 2.13 ($0.16), plan + rescue 2.17 ($0.18), all three
2.12 ($0.24). Plan + advisor is the recommended pair. For comparison, Claude Haiku 5.5 as
the coder took 2.82 rounds for $0.10 per exercise: about Qwen alone's speed, at more than
plan's cost. Method and numbers:
[reference/benchmark.md](skill/local-auditor/reference/benchmark.md).

Steering a running coder with notes from the main session fixed 12/12 runs that hit a requirement the spec never stated, where rescue fixed 0/12; on public exercises rescue did better (19 of 20 against 18 of 20). Details: [steering benchmark](skill/local-auditor/reference/benchmark.md#steering-a-running-agent-notes-vs-rescue).

The build team (`--team`, experimental) against one coder, on six multi-part tasks with hidden acceptance tests: the team finished in a median 104-110 s, against 222 s for one `--shallow` coder (paired p<0.01), for about 1.7x the tokens. It solved 14-15 of 18, against 17 of 18 for one coder; most of that gap is one ambiguous spec in the kit. Session reuse made no resolved difference. Details: [team benchmark](skill/local-auditor/reference/benchmark.md#the-build-team-vs-one-coder).

![Rounds to pass and Claude cost per pass for Qwen alone, Haiku 5.5 alone, Qwen + plan and Qwen + plan + advisor](skill/local-auditor/reference/benchmark-boxplot.png)

## Reference pages

All under `skill/local-auditor/reference/`; the installed skills read the same files.

| page | covers |
|---|---|
| [configuration.md](skill/local-auditor/reference/configuration.md) | requirements, `install.sh`, the config file, every `QWEN_*` variable, troubleshooting |
| [qwen-agent.md](skill/local-auditor/reference/qwen-agent.md) | the core command: roles, tool policy, depth, browser testing, the advisor, exit codes |
| [coding.md](skill/local-auditor/reference/coding.md) | `qwen-test`, `--test`, `--until-done`: task files, the worktree, exit codes 11-14 |
| [sweep.md](skill/local-auditor/reference/sweep.md) | `qwen-sweep`: builders, flags, output files, writing a builder |
| [interactive.md](skill/local-auditor/reference/interactive.md) | `qwen-agent --interactive` and `qwen-cc` |
| [deep-research.md](skill/local-auditor/reference/deep-research.md) | `qwen-deep-research`: SearXNG or Brave setup, depth presets, run folder, resume |
| [swarm.md](skill/local-auditor/reference/swarm.md) | `qwen-swarm`: workflows, the manifest, fences, the `wf` API, the debug, ui-test and optimize workflows |
| [limits.md](skill/local-auditor/reference/limits.md) | the fence at a glance, and what this lane gets wrong, measured |
| [vllm.md](skill/local-auditor/reference/vllm.md) | serving Qwen on vLLM: the chat-template fix that keeps the prefix cache |
| [team.md](skill/local-auditor/reference/team.md) | `qwen-agent --team`: the plan file, parts, the judge, ownership, the merge |
| [benchmark.md](skill/local-auditor/reference/benchmark.md) | full method and numbers |

Each skill's `SKILL.md` is the short version your Claude Code session reads:
[local-agent](skill/local-agent/SKILL.md), [local-auditor](skill/local-auditor/SKILL.md), [local-sweep](skill/local-sweep/SKILL.md),
[local-coder](skill/local-coder/SKILL.md), [local-deep-research](skill/local-deep-research/SKILL.md), [local-swarm](skill/local-swarm/SKILL.md).

## Development

```bash
python -m pytest            # unit tests plus offline end-to-end CLI tests
bash tests/test_install.sh  # install contract in a throwaway HOME
ruff check . && shellcheck install.sh skill/local-auditor/*.sh tests/*.sh tests/live/*.sh
```

The CLI tests use a fake `/v1/models` server and a fake `claude`, so nothing needs a GPU or
network; `TEST_BASH` picks the bash they run under. New sweep builders: [reference/sweep.md](skill/local-auditor/reference/sweep.md).

## License

[MIT](LICENSE)
