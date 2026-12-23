# Which Claude writes the plan: Opus 5.5 vs 5.6 (2026-12-23)

Short version: plans from Opus 5.5 saved two to three times as many rounds as plans from Opus 5.6, with Flash-Next
and with Muse doing the coding. The engine and the client version didn't make a visible difference.

**Read this first:** part of the gap may come from the benchmark. These are public exercises, Claude recognises most
of them, and 5.5 was much freer than 5.6 with hints about what the hidden tests expect
([below](#a-likely-reason-hints-about-the-tests)). On private code the gap may be smaller, or gone.

**Recommendation:** from what I have so far, use `--plan claude-opus-5-5 --advisor claude-opus-5-5`. Type the full name, because `opus` picks
your Claude Code's current Opus.

I ran this because Flash-Next + Claude looked worse on Basalt with Opus 5.6 than in the first round on vLLM with
Opus 5.5. That changed three things at once: the engine, Claude Code and Opus. So I ran both Opus versions on the
same day with everything else the same.

| Flash-Next setup | Engine | Claude Code | Solved /30 | Mean rounds per pass | Average | Solved in round 1 | Output tokens per solved | Claude $/pass |
|---|---|---|---:|---:|---:|---:|---:|---:|
| **+ Opus 5.5** | Basalt | 2.1.355 | 30, 29, 30 | 2.00, 2.00, 1.97 | **1.99** | 10, 10, 7 | 56k | 4.82 |
| **+ Opus 5.6** | Basalt | 2.1.355 | 30, 30, 29 | 2.43, 2.33, 2.59 | **2.45** | 5, 4, 4 | 58k | 5.63 |
| + Opus 5.5 (first round) | vLLM | 2.1.337 | 29, 30, 30 | 1.83, 2.07, 2.17 | 2.02 | 13, 8, 10 | 57k | 5.00 |
| Alone (1 pass) | Basalt | – | 30 | 2.83 | 2.83 | 2 | 73k | – |

Mean rounds counts solved tasks only. On the 29 tasks solved in every pass:

| Compared with Flash-Next alone on Basalt | Rounds alone | Rounds with Claude | Change |
|---|---:|---:|---:|
| Opus 5.5 | 2.83 | 1.95 | -0.87 |
| Opus 5.6 | 2.83 | 2.44 | -0.39 |

## The same with Muse

Muse Glimmer 1.5 30B, same harness, engine build and settings in all rows ([MUSE.md](MUSE.md)):

| Muse setup | Solved /30 | Mean rounds per pass | Average | Solved in round 1 | Output tokens per solved | Claude $/pass |
|---|---:|---:|---:|---:|---:|---:|
| **+ Opus 5.5** | 29, 29, 29 | 1.97, 2.07, 2.00 | **2.01** | 12, 11, 10 | 32k | 3.69 |
| **+ Opus 5.6** | 29, 28, 28 | 2.72, 2.93, 2.75 | **2.80** | 3, 2, 4 | 37k | 4.16 |
| Alone | 28, 28, 29 | 3.11, 3.04, 3.17 | 3.11 | 1, 2, 1 | 39k | – |

On the tasks solved in every pass of both arms, 5.5 saved 1.14 rounds (28 tasks) and 5.6 saved 0.37 (27 tasks).

## What I saw

- **The gap showed up in every pass.** For both models, the best 5.6 pass took more rounds than the worst 5.5 pass.
- **It's about rounds, not solve rate.** The solve counts are within a task or two of each other.

## A likely reason: hints about the tests

These tasks hide the tests, and some specs don't say what the function names or types should be. A round can
fail just because the model guessed the interface wrong. The bench tells Claude not to reproduce tests or
solutions from memory, and to say so if it recognises the exercise. Both versions said they wouldn't quote the tests,
but they read the rule differently:

- **Opus 5.6 often held back.** On `spiral-matrix`: "I can't confirm the hidden API", and it called the interface a guess.
- **Opus 5.5 often pointed the way.** On the same task it called one exact function name and return type "the right call".
  On another: "Hidden tests that read `.values` will fail with only `.array`."

A rough keyword count over the plans, both models together:

| | Opus 5.5 | Opus 5.6 |
|---|---:|---:|
| Plans that say what the tests or the usual interface probably look like | 79 of 180 | 20 of 179 |
| Plans that decline to confirm or supply something | 10 of 180 | 73 of 179 |

I haven't proven this is the cause. With Muse, the 5.5 plans with a hint did better than those without; with
Flash-Next they didn't. The first round of this bench also used 5.5, so its "+ Claude" gains may include some of this.
The fair test is private tasks that no model has seen, and I haven't run that.

## What this doesn't say

This isn't "Opus 5.6 is worse". It may simply have followed the bench rule more strictly. It's one job (writing a plan
for a smaller local model), one harness, two local models and 30 public tasks. I haven't tried 5.5 with Nano.

## Caveats

- The passes didn't alternate: for both models, all the 5.6 passes ran before the 5.5 passes.
- Eleven of the twelve Claude passes in the two Basalt comparisons ran on my everyday server port, where other requests could arrive. Don't read much into the times.
- Flash-Next alone on Basalt is a single pass, on an older version (0.8.0; the Claude passes used 0.9.0).

Setup: the Flash-Next weights and client settings from the
[Basalt pass](recipes/muse-glimmer-1.5-nvfp4-basalt/README.md#the-flash-next-passes-on-basalt), with
`--advisor` and `--plan` set to `claude-opus-5-5` or `opus` (5.6). Numbers per pass and per task:
[`results/`](results/).
