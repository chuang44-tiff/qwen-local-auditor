# The build team (`qwen-agent --team`)

Experimental, opt-in: one coder per part in its own clone, a judge on every part
that fails, and a merge into a result branch -- the ref is the run's only write
into your repository. Use it when the change splits into parts with separate owned
paths and a written interface; otherwise stay with `qwen-agent --until-done`.

```bash
qwen-agent --team plan.md -C <repo>     # --team must be the first argument
```

`--team --goal "TEXT"` has a planner draft a plan and print where it kept it. The team
sets its own policy: `--allow-dirty`, `-t`/`--toolset`, `-w`, `--test` and `--until-done`
are refused (exit 2); a dirty tree stops the run (exit 13). Building runs on Linux, macOS
and Windows (Git Bash). On Windows the Setup and test commands run without a shell, as
`--until-done`'s do, so put a script behind `bash -c '...'` rather than relying on `&&` or
`./setup.sh`; symlinks in the tree are written as plain files holding the link text (as
Git for Windows checks them out without Developer Mode), and an exec-bit-only change does
not show.

## The plan file

Sections with exact headings -- `# Goal`, `# Setup` (optional: one command line
run in each clone first), `# Test command`, `# Checklist` -- then one
`# Part: <id>` block per part: `Owns:` repo-relative paths, optional
`Provides:`/`Consumes:` naming the interface, the part's description, and
`## Checks`. Part ids are lowercase letters, digits and dashes (up to 24). Checks
use the harness grammar -- `- [ ] text -- check: cmd <command>` or
`-- check: test <selector>`; a line with no check is refused, as are unknown or
duplicated headings and shell-only command lines. Each part's checks must pass in
that part's clone alone -- a part never sees another's work until the merge -- so
test against the written interface; end-to-end behaviour belongs to the
`# Checklist`, run on the merged tree. The 2-part plan:

```
# Goal
Add the two halves.

# Test command
python3 -m pytest -q

# Checklist
- [ ] the suite is green -- check: cmd python3 -m pytest -q

# Part: api
Owns: src/api/
Provides: the api module.

Make the api answer.

## Checks
- [ ] the api check passes -- check: cmd python3 -m pytest -q tests/test_a.py

# Part: ui
Owns: src/ui/
Consumes: the api module.

Render from the api.

## Checks
- [ ] the ui check passes -- check: cmd python3 -m pytest -q tests/test_a.py
```

## The round loop

Rounds run until every part is ready or the run stops. Each round, every unfinished part
gets one coder turn -- coders run in parallel up to `--seats` (2..5), one seat kept free
for the judge -- then the part's checks and its admitted judge tests run against its
clone. A part whose checks pass is ready; a failing one goes to the judge before its next
turn. A part reaching `--max-rounds`, or leaving the same checks failing and the tree
unchanged two rounds running, stops the whole run; a part waiting on a hand-over, or on
a reopened owner, may get one turn past `--max-rounds`.

## The judge and the fail-first rule

A judge turn writes a diagnosis, then candidate tests under the part's reserved
`tests/judge/<part>/` inside its candidate dir `<run>/judge-cand/<part>-<n>/` (`parts/`
is sealed to every child, so the candidates live outside it), never source. The harness
runs each candidate against the code as it stands and admits it only if it fails first:
a test that passes before the work proves nothing. A candidate that refers to other
judge tests, the candidate dir or a machine path is refused. Under pytest the junit
report decides (some failing case, no errors, no collection errors, not skips alone);
without pytest the command must exit 1 exactly. At most `--judge-candidates` (3) are
admitted per turn, first by file name. Admitted tests are restored into
`tests/judge/<part>/` before every check run and bind every later round and the merged
tree's final verification. A test failing two consecutive rounds is dropped as disputed;
a second diagnosis of the same check raises an escalation; a judge turn is one report
line pointing at its `reply.md`.

## Ownership and protected files

Each path belongs to exactly one part. After every coder turn the harness reverts edits
outside the part's owned paths and names the findings in its next prompt; a coder needing
a change elsewhere writes `REQUEST: <path> | <change> | <why>` and the harness carries it
to the owner. When the requester's round failed, a request reopens an owner that was
already ready (at most twice per owner) and the requester waits; at the requester's next
turn, once the owner is ready, the harness copies its files into the requester's clone --
they stay the owner's, and the ownership check reverts any edit the requester makes to
them -- whether the owner was reopened or was still open. Existing test files and the
test configuration are protected -- a part may add a test file, never rewrite one tracked
at the base (`test_*.py`, `*_test.py`, `*_test.go`, `*.test.*`, `*.spec.*`, anything under
`test/` or `tests/`, and `conftest.py`, `pytest.ini`, `setup.cfg`, `tox.ini`,
`pyproject.toml`). `tests/judge/` is reserved for the judge; no part may own anything at
or under a submodule.

## Stops and exit codes

| exit | meaning |
|---|---|
| 0 | pass: merged, verified, published |
| 2 | usage, plan, preflight or config error |
| 8 | harness error (a job raised; the run directory is kept) |
| 11 | round cap, token budget or wall time hit; the merged code goes to `qla-team/<run id>-partial` (unverified) |
| 12 | no progress: the same checks failed two rounds running, tree unchanged; `qla-team/<run id>-partial` likewise |
| 13 | working tree dirty at start (commit first) |
| 14 | another run holds this repository's lock |
| 15 | integration stopped: the parts built but the merged tree did not verify; the merged code goes to `qla-team/<run id>-partial` (unverified) |
| 130 | interrupted (Ctrl-C) |

## Knobs

`--max-rounds`, `--repair-cap`, `--budget-tokens`, `--wall-time`, `--seats`,
`--judge-timeout`, `--judge-candidates`, `--turn-timeout`, `--reuse` and
`--context-ceiling`: each is a flag, else a `QWEN_TEAM_*` config variable, else a
built-in default -- the table is in [`configuration.md`](configuration.md).

## The result branch and what a pass keeps

A pass merges the part commits, verifies them (full check set, repairing one owner
up to `--repair-cap`) and publishes `qla-team/<run id>`, never rewriting a spent id;
judge tests ride on top (`team: judge tests`). A pass keeps `report.md`, `plan.md`,
`state.json`, `logs/` and `parts/`; any other outcome keeps the run directory whole.
A stopped build or integration publishes `qla-team/<run id>-partial`: the merged code
plus an empty commit naming the failing checks -- never verified, the exit code
unchanged. Interrupted, error, merge-conflict and setup-failed runs publish nothing.

Run directories live under `<cache>/qwen-agent/team`, named by a UTC run id.
`qwen-agent --team-clean <run id>` removes a stopped one; a live lock is refused.

## Session reuse by role

Coders resume their own session round to round, each part's judge its own; `--reuse off`
starts every turn fresh. Past the `--context-ceiling` (128000 tokens) the turn starts fresh
with a hand-off -- diff stat, last failure, latest diagnosis; a failed resume is retried once
as a fresh start.

## Role team (`--roles`)

Experimental, opt-in: `qwen-agent --team plan.md --roles` replaces the round-by-round
build with one scheduler that gives each part one job at a time, up to `--seats`.
Without `--roles` nothing below applies and every output is as described above.

| role | job |
|---|---|
| coder | builds the part's owned paths; its prompt carries the auditor's findings, the debuggers' diagnoses, sync notices and the last failing output |
| judge | as above: diagnoses a failing part and writes fail-first tests |
| auditor | read-only review of a part whose checks pass; `signoff` makes it green, `findings` send it back to its coder |
| debugger 1 and 2 | an episode for a part stuck on the same check: one looks for the bug in the part, one for the cause elsewhere (read-only); the first's candidate tests go through the same fail-first gate |
| rescue | one optional Claude call for a part still stuck after its episodes (`--rescue MODEL`): guidance for the next round, or a re-cut verdict that stops the part |

A part is `open`, `green-pending-audit`, `green` or `stopped`. A green part pushes its
owned files to its peers (they arrive in the peer's next turn, or re-check the peer if it
is green); a peer that breaks on them reopens, within the shared reopen cap
(2 per part). The knobs `--audit-cap`, `--stuck-after`, `--debug-episodes`,
`--rescue`, `--rescue-cap` and `--budget-seconds` are in
[`configuration.md`](configuration.md); `--audit-cap 0` turns the auditor off.

A stop is part-local: a part that errors, runs out of debug episodes or reopens, hits
the round cap or stalls, or is told to re-cut, stops alone while the rest carry on. The
run then ends `parts stopped` (exit 11, `-partial` ref) with `stop: ""` in `state.json`;
each part's own reason is in its `stopped` field and in `report.md`. If any part stopped
on an error the run ends `error <part>` instead (exit 8), the other parts still finish
and the `-partial` ref is still published. A re-cut stop keeps Claude's reason in the
part's `stopped` field as one line cut at 200 characters. A token budget, wall time,
`--budget-seconds` or an interrupt still ends the whole run.

`state.json` gains, per part, `state`, `busy`, `state_history`, `green_commit`, `audits`
(`round`, `verdict`, `n_findings`; a skipped audit reads `audit-skipped`),
`audit_rejections`, `accepted_over_audit`, `episodes`, `reopens`, `syncs_in`,
`syncs_out`, `sync_reopens`, `setup_failed`, `rescued` and `rescue`, and run-wide counts
of audits, accepted over audit, `debug_runs` and `rescues`. `report.md` gains a `## Roles`
section: per part the state history, the audit counts and the findings a part went green
over ("accepted over audit"), each debugger episode and whether the next round fixed its
checks, the rescue result and the syncs. Neither carries a model's thinking or its
diagnoses. The watch page shows the new agents as `<part>-auditor` and `<part>-debug-<k>`.

## Spec questions to Claude

A coder or judge blocked on what the plan left open can ask you (`ask_main`); every
question, answered or refused, lands in the report. Answer with
`qwen-agent --send <run id>/<agent> "the answer"` (agents are `<part>-coder` and
`<part>-judge`); the note rides into the agent's next prompt. A question that
cannot be sent comes back to its asker as a notice, and it decides for itself.
