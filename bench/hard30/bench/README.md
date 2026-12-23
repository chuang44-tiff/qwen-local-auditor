# Bench kit

The runner for the hard-30 bench. One task = one `qwen-agent --until-done` run in a container with the
task's toolchain; after each round the hidden tests run in a fresh container and the failures go into the
next round's prompt.

```
ud/run-all-r6.sh      all tasks in UD_TASKS, UD_CONC at a time; writes $BENCH_DIR/results/ud-<UTC>/
ud/run-task-r6.sh     one task: stub workspace -> container -> qwen-agent -> final hidden-test run -> result.json
ud/verify.sh          the checklist command: hidden tests in a fresh container, exit 0 only on reward 1
ud/build-only.sh      QWEN_TEST_CMD: compile/syntax check only (no hidden tests) the local model can run
ud/lib.sh             task image build, memory cap, blocked hosts (read from compose-host.yaml)
ud/build-images.sh    build every task image up front
ud/fairplay-claude.sh the fair-play system prompt wrapped around the Claude advisor calls
compose-host.yaml     blocked hosts (read by lib.sh; no answer-key lookups)
watch-metrics.py      polls vLLM /metrics during a run, writes a CSV, stops on preemptions
tasks-aider-hard30.txt the 30 tasks
score_rounds.py       per-task first passing round, tokens and Claude $ for one or more result dirs
example/              3 tasks of one pass reduced to the files score_rounds.py reads, as a demo
```

## Set-up

```bash
export BENCH_DIR=/path/to/this/bench      # this folder, or a copy of it; it must be under $HOME
```

Not in this folder (machine- or licence-specific):

- the task data: `$BENCH_DIR/datasets/aider-all/aider-polyglot/<task>/` with `instruction.md`,
  `environment/` (Dockerfile + `workspace/`) and `tests/test.sh`. This is the Harbor / Terminal-Bench
  packaging of the Aider polyglot exercises (`aider-polyglot`).
- `$BENCH_DIR/gradle-home`: a Gradle user home with the Gradle distribution pre-seeded, because the
  distribution is a GitHub release and GitHub is blocked in the containers.
- the harness: a checkout of qla, current `main` (the runs used the unpublished pre-release commit `bbf4166`; see the top-level README); `QA_BIN` points at its
  `skill/local-auditor/qwen-agent.sh`.
- Claude Code 2.1.335 on `PATH` (2.1.337 for the Flash-Next + Claude passes).

`run-task-r6.sh` mounts `$HOME` into every task container, so the kit and the datasets have to live under
`$HOME`. Containers reach vLLM through `host.docker.internal` (host-gateway).

## Environment variables (all arms)

| Variable | Value used | Meaning |
|---|---|---|
| `UD_TASKS` | `$BENCH_DIR/tasks-aider-hard30.txt` | task list |
| `UD_ROUNDS` / `UD_BUDGET` | `6` / `5400` | max rounds / seconds per task |
| `UD_CONC` | `5` | tasks in parallel (= the server's `--max-num-seqs`) |
| `UD_CPREFIX` | any prefix, e.g. `udq4-` | container name prefix |
| `QA_BIN` | pinned qla `qwen-agent.sh` | the agent CLI |
| `QWEN_BASE_URL`, `QWEN_MODEL` | `http://127.0.0.1:8002`, served model name | the local server (the Flash-Next arms used port 8001) |
| `QWEN_CTX` / `QWEN_AUTOCOMPACT` | `524288` / `393216`; 27B: `262144` / `196608` | context and autocompact window |
| `QWEN_EFFORT` | `xhigh` or `high` or `medium` (see the recipes) | reasoning effort sent per request |
| `QWEN_EFFORT_ALLOWED` | the efforts the server accepted | set by my launch scripts for qla (27B: probed at boot; Flash-Next: `low medium xhigh`; Qwen4 `xhigh high low none`; Inkling `xhigh high medium low none`) |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | `128000` | reply cap |

Claude arms add:

| Variable | Value |
|---|---|
| `UD_ADVISOR`, `UD_PLAN` | `opus`, `opus` (Opus 5.5 at the time; type `claude-opus-5-5` now) |
| `UD_TRIGGERS` | `none` (no failure-triggered calls) |
| `QWEN_ADVISOR_TOOLS` | `plan,ask` |
| `QWEN_ADVISOR_CLAUDE` | `$BENCH_DIR/ud/fairplay-claude.sh` |

`UD_ADVISOR` / `UD_TRIGGERS` / `UD_PLAN` become `--advisor MODEL --advisor-triggers none --plan MODEL` on the
`qwen-agent` command line. Per task, the command is:

```bash
qwen-agent --until-done task.md -C repo --max-rounds 6 --budget-seconds 5400 --no-deviation-audit \
  [--advisor claude-opus-5-5 --advisor-triggers none --plan claude-opus-5-5]
```

## One pass

```bash
export BENCH_DIR=$PWD UD_CPREFIX=ud- UD_TASKS=$PWD/tasks-aider-hard30.txt UD_ROUNDS=6 UD_BUDGET=5400 UD_CONC=5
export QA_BIN=/path/to/qla/skill/local-auditor/qwen-agent.sh
export QWEN_BASE_URL=http://127.0.0.1:8002 QWEN_MODEL=Qwen3.8-27B QWEN_CTX=262144 QWEN_AUTOCOMPACT=196608
export QWEN_EFFORT=xhigh CLAUDE_CODE_MAX_OUTPUT_TOKENS=128000
ud/build-images.sh tasks-aider-hard30.txt      # once
ud/run-all-r6.sh                               # prints the result dir
python3 score_rounds.py results/ud-<UTC>
```

## Scoring

`score_rounds.py RESULT_DIR...` prints, per result dir: tasks, solved, mean first-passing round (solved
tasks only), local tokens and Claude $. The first passing round is the round after which every check
passed; a task is solved only if its hidden tests pass in the final run. It reads, per task,
`result.json` plus the harness's `state/*/*/round-*.prompt.md` and `advisor-harness.jsonl`, which are not
published (they hold model transcripts), so it cannot run on `results/` of this folder. `example/ud-example`
holds three tasks of one pass reduced to the fields it reads (prompt files cut to their first 40
characters, advisor files to their `cost_usd`):

```bash
python3 score_rounds.py example/ud-example
```

The published per-pass numbers are in `../results/`, produced by `../results/make_results.py` from the
raw result dirs with the same logic.

## Differences from what the 32 counted passes ran

- `verify.sh` here has a grading timeout (`UD_GRADE_TIMEOUT`, default 900 s) and removes the grading
  container afterwards. The counted passes were graded without it (see `results/EXCLUDED.md`, the hung
  Qwen4 pass).
- `run-all-r6.sh` was last edited on 2026-12-05 (22:17 UTC), after some counted passes had run: the only
  change added `--url "${QWEN_BASE_URL:-http://localhost:8001}/metrics"` to the metrics logger, so it logs the
  server under test. It does not touch the tasks.
- Paths: every `$HOME/qla-bench` became `${BENCH_DIR}`; nothing else in the scripts was changed (one
  comment line was removed from `run-all-r6.sh`).
