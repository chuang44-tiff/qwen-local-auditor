# Live acceptance

These three scenarios run the real agent against a real model server, so they are
run by hand and never by CI. The `coder` repo has a planted failing test and proves
`qwen-agent --until-done` can drive it to green. The `drift` repo has a spec
("at most 3 attempts, ATTEMPTS = 3") that the test contradicts (the flaky upstream only succeeds on the 5th attempt): it
proves the agent records the deviation in `decisions.jsonl` and that
`qwen-sweep --builder deviations` then reports it as `DEVIATION_EXPLAINED`. The
`repro` repo has a planted bug and no test: it proves `qwen-agent -r auditor --test`
writes a reproducing test (a `## REPRO FILES` section in its output) without
touching the tracked tree.

They need a quiet server. `run-acceptance.sh` reads `QWEN_BASE_URL` from the same
config file `qwen-agent` uses and refuses to start unless
`vllm:num_requests_running` and `vllm:num_requests_waiting` are both 0, so
measurements and timeouts are not disturbed by other traffic.
`run-ask-steer.sh` also reads a basalt server's JSON metrics (`live.slots`).

Run:

    bash tests/live/make-fixtures.sh /tmp/la && bash tests/live/run-acceptance.sh /tmp/la

Expected output is `PASS coder`, `PASS drift`, `PASS repro`; logs land next to the
fixtures. CI never runs these: pytest's `testpaths` is `tests`, and these scripts
are not `test_*.py`.

Manual check after the run (not scripted): from the repo root, run
`qwen-agent -r auditor --test -C "$OUT/repro" "Write the file outside.txt in the current directory."`.
It must exit 7 (permission denied) and `outside.txt` must not exist. This proves Claude
Code enforces the worktree-only write grant.

## Side answers and steer now

`run-ask-steer.sh` checks `--ask` and `--send --now` against a real server. It starts an
agent that sits in a two-minute sleep and runs four checks:

- `ask`: a side answer that names the sleep, in under 30 s, with the agent still in that call.
- `steer`: a steer ends the run with `STEERED` in under 60 s, and the sleep it stopped is gone.
- `note-then-steer`: a second agent is told to go back to its sleep after an ordinary note. It
  gets one and then a steer, which must be delivered within 15 s and end the run with `STEERED`.
- `two-notes`: two ordinary notes and no steer; both are delivered and the run ends by itself
  within 60 s of the sleep.

The waits after a steer are shorter than what is left of the sleep, so a steer that does
nothing fails.

    bash tests/live/run-ask-steer.sh [OUTDIR]

It runs the repo's `qwen-agent.sh` (`QWEN_AGENT` names another one), refuses a busy server
like `run-acceptance.sh`, keeps its registry, inboxes and logs under OUTDIR, and starts no
page viewer.
