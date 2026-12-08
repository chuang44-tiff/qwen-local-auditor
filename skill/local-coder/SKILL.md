---
name: local-coder
description: Have the local model implement a change against a written task and checklist, looping until every check passes, via `qwen-agent --until-done`. Use when the work is a well-specified code change whose completion can be checked by tests or commands - implement a feature to a spec, fix failing tests, apply a migration across files. Claude writes the task file and checklist; the harness, not the model, decides when it is done.
---

# Local coder

## 1. Write the task file (you, in this session)

```markdown
# Goal
<one paragraph>

# Spec
<the spec, or a path to it>

# Checklist
- [ ] <item> -- check: test <test id or path>
- [ ] <item> -- check: cmd <command that exits 0 when the item is done>
- [ ] <item> -- check: none          (allowed; reported as UNVERIFIED)
```

Write the ` -- check:` suffix only once per line, at the end. A line with no valid suffix
whose prose contains "check:" is refused. When item text quotes the syntax, the last valid
` -- check:` on the line is the check and anything before it is item text; anything that
still reads like a marker after it, or text after `check: none`, is refused. A `cmd` check
runs without a shell: `&&`, `|`, `;` or a redirect as a separate word, and a leading `cd` or
`NAME=value`, are refused when the task file is read, so wrap such a command in
`sh -c '...'` (for example `-- check: cmd sh -c 'cd sub && pytest -q'`).

Make every item checkable. The local model cannot tick items or edit this file.
For batch edits across many files, give one item per file.

## 2. Run it

```bash
qwen-agent --until-done task.md -C <repo>            # commit first, or add --allow-dirty
```

It runs as `-r coder --test` (`--test-no-cmd`, the same fence with no shell, when no check is
a `test` check and QWEN_TEST_CMD is unset). QWEN_TEST_CMD is needed only when the checklist
has `test` checks; set it in `~/.config/qwen-agent/config`. A `test` selector is a test id or
path, or `-k EXPR`: no options, no absolute paths, no `..`.
Supervisor options: `--max-rounds N` (default 8), `--budget-tokens N`,
`--budget-seconds N`, `--allow-dirty`, `--no-deviation-audit`.
It refuses a prompt and the per-run flags (`-f`/`--prompt-file`, `--stdin`,
`--resume`, `-w`, `-o`, `--dry-run`, `--json`) with exit 2.
DEPTH IS THE DEFAULT: every coder round already gets the deep coder text, a review
round after the checks first pass, and subagent delegation — `--probe` is NOT implied
for a coding loop and stays typed: it runs the whole loop in a sandbox and returns a
`patch:` instead of editing your tree. `--shallow` restores the plain loop; `--deep`
types all four (`reference/coding.md`, "Depth: the rounds are deep by default").
Claude calls are off unless the config file turns them on (`QWEN_ADVISOR`, `QWEN_RESCUE`,
`QWEN_PLAN`; an exported variable is ignored) or you type `--advisor MODEL`, `--rescue MODEL`
or `--plan MODEL` for one run; `off` turns a configured one off. Advisor: every round may ask
through your `claude` login on ONE budget for the run (`QWEN_ADVISOR_MAX_CALLS`, default 4;
the deviation audit never gets it). Rescue: after a failing round, Claude is asked what went
wrong and the advice goes into the next round. Claude gets read tools on the repo
(`QWEN_CLAUDE_TOOLS=0` removes them). The code, questions, failing output and any file it
reads leave this machine. `qwen-agent --show-claude` prints the effective settings.

The run also prints `watch: <url>` on stderr: its live page — rounds, agents, states and
timings. The page shows names, roles, states and timings, the goal or title, the coder
report's one-line stop reason and the events' why/attention text, and for the coder the tool
it is on right now with a trimmed INPUT (a path, a pattern, or the start of its command) —
never prompts, transcripts, model reasoning or what a tool returned. Pass that link to the
user when the loop starts. The viewer keeps running between runs; run `python lib/watch.py
stop` only when the user asks.
`QWEN_WATCH_HOST` (e.g. your Tailscale address) and `QWEN_WATCH_PORT` move the page off
its local-only default so another machine can view it; `QWEN_WATCH=0` switches it off.

## 3. Read the result

The last stdout line is `report: <path>`. `report.md` has the final checklist with
evidence, the stop reason, the depth mode and switches used, the decision log, the new
files and the denied tool calls.

| exit | meaning | what to do |
|---|---|---|
| 0 | every check passed, no unlogged deviation | review the diff (local-auditor), then commit |
| 2 | usage error or refused flag | fix the command |
| 4, 8 | server API error, or harness problem | run `qwen-agent --preflight-only` |
| 11 | round limit or budget hit | read the report; raise the limit or split the task |
| 12 | no progress: same failing checks two rounds running, and the agent changed nothing | read the evidence, fix the task or do it yourself |
| 13 | dirty tree at start | commit, or pass `--allow-dirty` |
| 14 | another run holds this repo | wait, or remove a stale lock named in the message |
| 130 | interrupted (Ctrl-C) | re-run when ready |

A failing round can ask the main session for help while the loop keeps going: `local-auditor/reference/ask-main.md`.

## Team

A change that splits into parts with separate owned paths and a written interface
between them can be built by the team instead: one coder per part in its own clone,
a judge on failure, everything merged into a result branch. Not for a coupled
change that no file boundary can separate.

```bash
qwen-agent --team plan.md -C <repo>      # --team must be the first argument
```

The plan names the goal, the test command and the parts with the paths each owns;
the recipe is in `local-auditor/reference/team.md`. Commit before running: a dirty
tree exits 13 and another run's lock 14, as for until-done; exit 15 means the parts
built but the merge into the result branch stopped.
`--team plan.md --roles` adds an auditor, two debuggers and an optional `--rescue MODEL`
cloud call (reference/team.md, "Role team"); a part can then stop alone.

## 4. Deviations

The coder records every deliberate departure from the spec as a `## DEVIATION`
block (SPEC, DID, WHY, EVIDENCE). A departure without one keeps the task open.
Decide each recorded deviation yourself: accept it, or change the spec.
To audit a finished run against the spec, use `local-sweep` with `--builder deviations`.

If a qwen-agent or qwen-swarm run prints the "Claude settings changed" notice, relay it to the user verbatim.
