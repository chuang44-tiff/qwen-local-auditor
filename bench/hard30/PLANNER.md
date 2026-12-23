# Which Claude writes the plan: Opus 5.5 vs 5.6 (2026-12-23)

Short version: with Flash-Next doing the coding, plans from Opus 5.5 saved about twice as many rounds as plans
from Opus 5.6. The engine and the client version didn't make a visible difference.

**Recommendation:** use `--plan claude-opus-5-5 --advisor claude-opus-5-5`. Type the full name, because `opus` picks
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

## What I saw

- **The gap showed up in every pass.** The best 5.6 pass took more rounds than the worst 5.5 pass, on either engine.
- **It's about rounds, not solve rate.** Both versions solved 29 or 30, and Flash-Next wrote about the same amount.
- **I don't know why.** Both made about the same number of plan calls and answered about as many questions.

## What this doesn't say

This isn't "Opus 5.6 is worse". It's one job (writing a plan for a smaller local model), one harness, one local
model and 30 tasks. I haven't tried 5.5 with Muse or Nano, so their Claude
numbers, all from 5.6, may be low too.

## Caveats

- The three 5.6 passes ran in the morning and the three 5.5 passes in the afternoon, not alternating.
- All six ran on my everyday server port, where other requests could arrive. Don't read much into the times.
- Flash-Next alone on Basalt is a single pass, on an older version (0.8.0; the Claude passes used 0.9.0).

Setup: the Flash-Next weights and client settings from the
[Basalt pass](recipes/muse-glimmer-1.5-nvfp4-basalt/README.md#the-flash-next-passes-on-basalt), with
`--advisor` and `--plan` set to `claude-opus-5-5` or `opus` (5.6). Numbers per pass and per task:
[`results/`](results/).
