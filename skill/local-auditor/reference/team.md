# The build team (`qwen-agent --team`)

Experimental, opt-in: one coder per part in its own clone of your repository, a
judge on every part that fails, and a merge of all parts into a result branch --
the ref is the run's only write into your repository. Use it when the change splits
into parts with separate owned paths and a written interface between them; a change
no file boundary can separate stays with `qwen-agent --until-done`.

```bash
qwen-agent --team plan.md -C <repo>     # --team must be the first argument
```

`--team --goal "TEXT"` has a planner draft a plan and print where it kept it. The
team sets its own policy: `--allow-dirty`, `-t`/`--toolset`, `-w`, `--test` and
`--until-done` are refused (exit 2); a dirty tree stops the run (exit 13). Linux
and macOS only: `--team` refuses on Windows (exit 2).

## The plan file

Sections with exact headings -- `# Goal`, `# Setup` (optional: one command line
run in each clone first), `# Test command`, `# Checklist` -- then one
`# Part: <id>` block per part: `Owns:` repo-relative paths, optional
`Provides:`/`Consumes:` naming the interface, the part's description, and
`## Checks`. Part ids are lowercase letters, digits and dashes (up to 24). Checks
use the harness grammar -- `- [ ] text -- check: cmd <command>` or
`-- check: test <selector>`; a line with no check is refused, as are unknown or
duplicated headings and command lines only a shell could run. Each part's checks
must pass in that part's clone alone -- a part never sees another part's work
until the merge -- so test a part against the written interface (a stub, a fake
or an injected function), and leave end-to-end behaviour to the plan's
`# Checklist`, which runs on the merged tree. The 2-part plan:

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

Rounds run until every part is ready or the run stops. Each round, every unfinished
part gets one coder turn -- coders run in parallel up to `--seats` (2..5), one seat
kept free for the judge -- then the part's checks and its admitted judge tests run
against its clone. A part whose checks pass is ready; a failing one goes to the
judge before its next turn. A part stops on its own at `--max-rounds`, or when two
rounds running leave the same checks failing and the tree unchanged.

## The judge and the fail-first rule

A judge turn writes a diagnosis, then candidate tests under the part's reserved
`tests/judge/<part>/` inside its candidate dir `<run>/judge-cand/<part>-<n>/`
(`parts/` is sealed to every child, so the candidates live outside it), never
source. The harness runs each candidate against the code as it stands and admits
it only if it fails first: a test that passes before the work proves nothing. A
candidate that refers to other judge tests, the candidate dir or a machine path is
refused at admission. Under pytest the junit report decides (some failing case, no
errors, no collection errors, not skips alone); without pytest the command must exit 1 exactly. At most
`--judge-candidates` (3) are admitted per turn, first by file name. Admitted tests
are restored into `tests/judge/<part>/` before every check run and are binding:
every later round, and the final verification of the merged tree, executes them. An
admitted test failing two consecutive rounds is dropped as disputed; a second
diagnosis of the same failing check raises an escalation in the report, where a
judge turn is one line pointing at its `reply.md` for the whole answer.

## Ownership and protected files

Each path belongs to exactly one part. After every coder turn the harness reverts
edits outside the part's owned paths and names the findings in its next prompt; a
coder needing a change elsewhere writes `REQUEST: <path> | <change> | <why>` and
the harness carries it to the owner. Existing test files and the test configuration
are protected -- a part may add a test file, never rewrite one tracked at the base
(`test_*.py`, `*_test.py`, `*_test.go`, `*.test.*`, `*.spec.*`, anything under
`test/` or `tests/`, and `conftest.py`, `pytest.ini`, `setup.cfg`, `tox.ini`,
`pyproject.toml`). `tests/judge/` is reserved for the judge; no part may own
anything at or under a submodule.

## Stops and exit codes

| exit | meaning |
|---|---|
| 0 | pass: merged, verified, published |
| 2 | usage, plan, preflight or config error |
| 8 | harness error (a job raised; the run directory is kept) |
| 11 | round cap, token budget or wall time hit |
| 12 | no progress: the same checks failed two rounds running, tree unchanged |
| 13 | working tree dirty at start (commit first) |
| 14 | another run holds this repository's lock |
| 15 | integration stopped: the parts built but the merged tree did not verify |
| 130 | interrupted (Ctrl-C) |

## Knobs

`--max-rounds`, `--repair-cap`, `--budget-tokens`, `--wall-time`, `--seats`,
`--judge-timeout`, `--judge-candidates`, `--turn-timeout`, `--reuse` and
`--context-ceiling`: each is a flag, else a `QWEN_TEAM_*` config variable, else a
built-in default -- the table is in [`configuration.md`](configuration.md).

## The result branch and what a pass keeps

A pass merges the part commits into one linear history in a scratch clone, runs the
plan checklist, the part checks and every active judge test over it (repairing one
owned failure at a time up to `--repair-cap`), and publishes `qla-team/<run id>` --
a spent run id is never rewritten; the admitted judge tests ride on top as a commit
(`team: judge tests`). A pass keeps `report.md`, `plan.md`, `state.json`, `logs/`
and `parts/` and deletes the clones, the judge's `judge-cand/` dirs and the scratch
merge; any other outcome publishes nothing and keeps the whole run directory.

Run directories live under `<cache>/qwen-agent/team`, named by a UTC stamp (the run
id). `qwen-agent --team-clean <run id>` removes a stopped one (id or path); a run
whose lock is live is refused.

## Session reuse by role

Builders (the coders) resume their own session round to round, and each part's
judge its own. `--reuse off` starts every turn fresh. Past the
`--context-ceiling` (128000 tokens) a session is not resumed: the turn starts fresh
with a hand-off -- what changed in the clone, the last failing output, the judge's
latest diagnosis. A failed resume is retried once as a fresh start.

## Spec questions to Claude

A coder or judge blocked on what the plan left open can ask you (`ask_main`); every
question, answered or refused, lands in the report. Answer with
`qwen-agent --send <run id>/<agent> "the answer"` (agents are `<part>-coder` and
`<part>-judge`); the note rides into the agent's next prompt. A question that
cannot be sent comes back to its asker as a notice, and it decides for itself.
