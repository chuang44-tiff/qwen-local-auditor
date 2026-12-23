# Benchmark: the Claude settings

Which optional Claude calls are worth turning on, and what do they cost? The local coder is
Qwen3.8-Flash-Next ($0 in API dollars). Claude is Opus 5.5 with read tools on; costs are
API-equivalent dollars at list price. For a price comparison, Claude Haiku 5.5 also ran as
the coder on its own, priced at what Claude Code recorded.

**Setup:** the 30 Aider polyglot exercises the local model failed most often (C++, Go, Java,
JavaScript, Python, Rust), run with `qwen-agent --until-done` for up to six rounds; after each
round the hidden tests run and the failures go to the next round. **Score:** the round in
which every test first passes, unsolved = 7, lower is better. 5 or 10 full passes per setup,
1,800 exercise runs (October 2026).

## Results

| setup | passes | mean round | passed in round 1 | Claude cost per exercise | rounds vs plan (Tukey p) |
|---|---|---|---|---|---|
| Qwen alone | 5 | 2.87 | 4% | $0 | +0.46 (<0.0001) |
| Haiku 5.5 as the coder (no Qwen) | 10 | 2.82 | 10% | $0.10 | +0.41 (<0.0001) |
| advisor only | 5 | 2.61 | 10% | $0.10 | +0.19 (0.28) |
| plan | 10 | 2.41 | 24% | $0.09 | – |
| **plan + advisor** | 10 | **2.13** | **34%** | $0.16 | **-0.29 (0.002)** |
| plan + rescue | 5 | 2.17 | 23% | $0.18 | -0.25 (0.07) |
| plan + advisor + rescue | 5 | 2.12 | 31% | $0.24 | -0.29 (0.015) |

![Rounds to pass and Claude cost per pass for Qwen alone, Haiku 5.5 alone, Qwen + plan and Qwen + plan + advisor](benchmark-boxplot.png)

Each dot is one pass of 30 exercises; the p-values on the figure are Welch t-tests on pass
means, Holm-corrected within each panel.

Plan reviews the approach once, before the first file edit; advisor gives the coder an `ask`
tool (up to 4 questions per run); rescue diagnoses each failing round for the next one
([qwen-agent.md](qwen-agent.md#advisor---advisor-model-experimental)).

## What the numbers say

- **Claude makes the coder faster, not more often right.** Every Qwen setup solved 96-99% of
  the exercises; Haiku solved 94%.
- **Plan is most of the gain** (2.87 to 2.41 rounds) for one call per exercise. **Advisor on
  top** saves 0.29 more (95% interval over exercises -0.49 to -0.13). Rescue on top of
  plan + advisor added nothing (2.13 to 2.12) and cost the most.
- **Haiku as the coder matched Qwen alone** (2.82 against 2.87, Welch p=0.36), and **Qwen +
  plan beat it on rounds and on cost**: $2.60 of Claude per 30 exercises against $3.14
  (p<0.0001). Plan costs the same on every exercise while Haiku's varies, so on a different
  exercise set the cost gap could close.

**Recommended:** plan + advisor (`QWEN_PLAN=claude-opus-5-5`, `QWEN_ADVISOR=claude-opus-5-5`), about $4.80 of Claude
per 30 hard exercises; rescue stays off. This matches Anthropic's advisor findings that calls
at fixed points beat leaving the call to the executor
([advisor strategy](https://platform.claude.com/docs/en/about-claude/models/optimizing-for-cost-and-intelligence#advisor-strategy-escalate-hard-decisions),
[advisor tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool)).

**Statistics:** across all setups, ANOVA on pass means F=33.8, p=3.4e-17 (60 passes). The
table's p is Tukey HSD over all pairs. Because every pass repeats the same 30 exercises,
intervals are bootstrapped over exercises (10,000 draws). **Limits:** one local model, one
task set, today's prices; five-pass setups cannot rule out small effects. Wall-clock time is
not compared: the Haiku runs did not use the local GPU.

## How the runs were kept honest

- **No answer keys.** The coder has no web tools, and the hosts serving the exercises' tests
  and reference solutions are blocked. Claude is told not to recite them from memory.
- **Recall check.** Haiku passed in round 1 more often than Qwen alone (10% against 4%), but
  not once repeats of the same exercise are accounted for (p=0.30). That cannot prove
  nothing was recalled.
- **Missing helper files.** Some exercises use helper files the grader adds but the coder's
  copy lacks. Qwen wrote them on its own; Haiku got one extra instruction line allowing it.
- **All tests count, graded separately.** Every test case is enabled (Harbor's adapter runs
  only the first for C++, Rust and JavaScript), and each check runs in a fresh container.

## Steering a running agent: notes vs rescue

Can the main session fix a running coder better than rescue can? A note
(`qwen-agent --send`, [qwen-agent.md](qwen-agent.md#steer-a-running-agent)) reaches the agent
while it works; rescue (`--rescue opus`) asks Claude after a failing round. Qwen3.8-Flash-Next
under `--until-done --max-rounds 2`, plan and advisor off, November 2026.

| test | no help | rescue | note from the main session |
|---|---|---|---|
| a note sent mid-run (add a file, change a convention, leave a file alone, add a line to a one-shot answer): followed | 0/12 | no equivalent: rescue runs only between rounds | 12/12 |
| round 1 fails on a rule the spec never states (4 exercises, checker prints only FAIL): passed round 2 | 0/12 | 0/12 | 12/12 |
| 20 Aider polyglot exercises: passed | 14-18 (6 runs) | 19 of 20 | 18 of 20 |
| the same 20: round-1 failures passed in round 2 | 38/60 | 10/10 | 5/7 |
| Claude cost | $0 | $0.73 (12 calls) and $0.95 (10 calls) | the main session's own context |

- **On public exercises rescue is the better fixer.** It reads the failure and the code, and it
  also remembers the exercise's canonical tests: one diagnosis cited them and caught a second
  bug the failure output had not shown yet. The notes were written from the same failure
  output, without the hidden tests.
- **Notes win where the answer is not in the repository:** a requirement only the person
  knows, a change of plan, or work to stop. Rescue saw the same spec and the same FAIL as the
  agent and fixed none of the four unstated rules.
- **Bad tests.** Two of the seven failures in the notes run were the agent's own wrong test;
  the note said to delete it, and both passed.
- **Delivery.** All 33 notes were delivered while the agent was running. The streamed launch
  that carries them hands `claude` the same flags, prompt and environment as the old launch
  (`tests/test_stream_parity.py`).

**Limits:** one run per setup on the 20 exercises, so their differences are not significant;
the main session's notes were written by Claude.

## The build team vs one coder

Does `qwen-agent --team` beat one `--until-done` coder on a task that splits into parts,
and does session reuse help? Six small repos, each a build of 2 or 3 parts with a written
interface between them: a calculator (parser + evaluator), a ledger (storage + service +
report), a rate limiter and its client, a config tool (loader + validator + migration), a
search index (tokenizer + index + query), and a wire protocol change that does not split
well (the control). Each part has one rule that the plan does not state; a check script
outside the repository enforces it, so a coder learns the rule only from the failing
output. Every run is scored on **hidden acceptance tests** that no agent sees. Four arms,
3 reps each, 72 runs (November 2026), one run at a time, the same server and round cap
(8; per part for the team), every Claude feature off:

| arm | solved | median wall s | median tokens (in + out) |
|---|---|---|---|
| one coder, default depth (`--until-done`) | 17/18 | 586 | 158,894 |
| one coder, `--shallow` | 17/18 | 222 | 75,638 |
| team, `--reuse off` | 14/18 | 104 | 131,175 |
| team, `--reuse on` | 15/18 | 110 | 130,508 |

- **Speed:** the team is faster than both single arms. Paired by task and rep (Wilcoxon
  signed-rank), the median gain over `--shallow` is 123 s with reuse off (p<0.001) and
  103 s with reuse on (p=0.003); over default depth it is about 480 s (p<0.001). Team
  children always run shallow, so the `--shallow` arm is the fair comparison.
- **Tokens:** the team spends about 1.7x the shallow coder's tokens, and about 0.8x
  the default-depth coder's.
- **Reuse:** on vs off shows no resolved difference in wall time (p=0.11), tokens or
  solve rate. The cached share is 73% with reuse on and 69% with it off.
- **Solve rate:** the team trails by 2 or 3 of 18, which 3 reps cannot resolve. Most
  of the gap is one kit defect: the ledger spec says a zero change "has no sign", but the
  hidden test wanted `+0.0%`. 5 runs missed it (4 team, 1 single). With that test set
  aside, the counts are 18, 17, 17 and 16 of 18.
- **The one hard failure** (team, reuse on, wire protocol) was a part that needed a
  constant in a file owned by a part that had already finished. That build could not
  route the request, and the requester stopped. The shipped team reopens a finished owner
  when a failing round asks it for a change (at most twice per owner) and then copies the
  owner's files into the requester's clone. Rerun after that change, the wire protocol
  task solved 6 of 6 across both team arms, 11/11 hidden tests each. Two of those runs
  used the new path.
- **The judge** ran in 33 of the 36 team runs. It made 1 disputed drop. A judge that
  tests its own earlier tests is refused at admission; in a pilot run without that
  refusal, one task took 705k tokens, against a median of 128k with it.

When to use the team: the change has parts with separate owned paths and a written
interface, and wall time matters more than tokens. A change no file boundary can separate
stays with one coder.

## The role team vs one coder (single-part tasks)

Do the `--roles` auditor and debuggers help on tasks that do not split? The hard-30 set
(the 30 Aider polyglot exercises the local model failed most often) was run as one part
per task in three arms, on one frozen build, in December 2026: one `--until-done` coder,
`--team` with one part, and `--team --roles` with one part. Every arm had 6 rounds, the
same compile-only test command during a turn, the hidden tests between rounds, and every
Claude feature off. The score is the round in which the hidden tests first passed
(unsolved counts as 7).

| arm | solved | mean round | median tokens (in + out) |
|---|---|---|---|
| one coder (`--until-done`) | 29/30 | 2.73 | 78,753 |
| team, one part | 28/30 | 3.20 | 142,742 |
| team `--roles`, one part | 27/30 | 2.90 | 127,276 |

- **No gain on single-part tasks.** Paired by task, `--roles` needed fewer rounds than
  the single coder on 7 tasks, more on 7, and the same on 16. The solved gap (2 of 30) is
  inside the noise of this set: reruns of the same arm move by up to 3.
- **Cost:** both team arms spend about 1.6 to 1.8x the single coder's median tokens.
- **The roles did run:** 28 audits (27 sign-offs, 1 finding) and 17 debugger episodes
  on 15 tasks.
- **Reruns:** 3 tasks of the one-part team arm were rerun after fixes to the benchmark
  runner (task text with `# ` lines in code blocks, and fixture files under `tests/`),
  and 2 stopped runs were graded on their partial commit. The plan parser now skips
  code fences.
- **Wall time** is not compared: the single coder ran 5 tasks at a time, the team arms
  2 tasks with 2 seats each.

When to use `--roles`: a team build whose parts need a second look or get stuck. For a
change one coder can own, `--until-done` stays the cheaper choice.
