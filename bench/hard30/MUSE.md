# Muse Glimmer 1.5 30B on the same 30 tasks (2026-12-22)

I ran Meta's Muse Glimmer 1.5 30B (NVFP4) through the hard-30 bench, 3 passes alone and 3 with Claude Opus
planning. Short version: it lands about one task behind Flash-Next, writes about half the tokens, and gets a
small gain from a Claude plan.

**Corrected 2026-12-23:** this page first said Claude helped Muse much less than Flash-Next. That compared Opus 5.6
(Muse) with Opus 5.5 (Flash-Next). With 5.6 for both, the gain is about the same: [PLANNER.md](PLANNER.md).

| Setup | Engine | Passes | Solved /30 | Mean rounds | Output tokens per solved | Claude $/pass |
|---|---|---:|---:|---:|---:|---:|
| **Muse alone** | Basalt | 3 | 28, 28, 29 | 3.11 | **39k** | – |
| **Muse + Claude (Opus 5.6)** | Basalt | 3 | 29, 28, 28 | 2.80 | **37k** | 4.16 |
| Flash-Next alone | Basalt | 1 | 30 | 2.83 | 73k | – |
| Flash-Next + Claude (Opus 5.6) | Basalt | 3 | 30, 30, 29 | 2.45 | 58k | 5.63 |
| Flash-Next alone | vLLM | 3 | 30, 29, 29 | 2.94 | 82k | – |
| Flash-Next + Claude (Opus 5.5) | vLLM | 3 | 29, 30, 30 | 2.02 | 57k | 5.00 |

Everything runs at xhigh effort, 5 tasks at a time, on one RTX PRO 6000. Mean rounds counts solved tasks only.

## What I saw

- **It's light on tokens.** 39k output tokens per solved task, against 73k for Flash-Next on the same engine.
- **It's quick.** The passes alone took 60, 30 and 34 minutes; the one Flash-Next pass on Basalt took 72. In a
  separate speed test Muse wrote about 410 tokens/s for one request and 830 in total for five, using Meta's drafter.
- **Claude helped it a little.** On the tasks solved in every pass of both arms, a plan from Opus 5.6 saved Muse
  0.37 rounds, about the same as Flash-Next on this engine (0.39). With Opus 5.5, Flash-Next saved 0.87. I haven't
  tried 5.5 with Muse.
- **It has a blind spot.** Muse failed Go `robot-simulator` in all 6 passes. Rust `dot-dsl` failed in 3 of 6.

## My take

I'd run Muse on its own and skip the paid planner. For hard coding with Claude in the loop, Flash-Next with
Opus 5.5 is still my pick. A one-task gap over 3 passes is too small to rank them on quality.

## Caveats

- **Small sample:** 3 passes per setup, 30 public tasks, no significance tests. Flash-Next alone on Basalt is one pass.
- **Different engines:** the earlier Flash-Next passes ran on vLLM. The Basalt rows are the fairest
  comparison for tokens. Time is only a rough guide even there: the pass alone ran on an older Basalt (0.8.0)
  without the conversation cache Muse had.
- **Other differences from the first round:** a newer Claude Code (2.1.355; 2.1.335 and 2.1.337 before), a
  smaller client context for Muse (256k, compacting at 130k; Flash-Next used 256k/192k on Basalt and 512k/384k
  on vLLM), and a time limit on the hidden tests that the first round didn't have.
- **Not interleaved:** the Claude passes ran after the alone passes. Claude passes 2 and 3 ran on my everyday
  server, where other requests could arrive.
- **The tasks were picked from Flash-Next's failures,** so "hard" means hard for Flash-Next.

Recipe: [`recipes/muse-glimmer-1.5-nvfp4-basalt`](recipes/muse-glimmer-1.5-nvfp4-basalt/README.md). Numbers per
pass and per task: [`results/`](results/). How output tokens are counted: [README](README.md#output-tokens).
