# Mistral 5 Nano (preview) on the same 30 tasks (2026-12-23)

I ran Mistral's 5 Nano preview through the hard-30 bench on one RTX PRO 6000: 3 passes alone and 2 full passes with
Claude Opus planning. Short version: it generates tokens faster than anything else I've put on this card, but it
solves a little less than Muse or Flash-Next and writes far more than Muse to get there.

| Setup (all on Basalt) | Passes | Solved /30 | Mean rounds | Output tokens per solved | Minutes per pass | Claude $/pass |
|---|---:|---:|---:|---:|---:|---:|
| **Nano alone** | 3 | 27, 27, 27 | 3.30 | **92k** | 55, 58, 59 | – |
| **Nano + Claude** | 2 | 27, 28 | 2.98 | **73k** | 46, 50 | 6.54 |
| Muse alone | 3 | 28, 28, 29 | 3.11 | 39k | 60, 30, 34 | – |
| Muse + Claude | 3 | 29, 28, 28 | 2.80 | 37k | 27, 31, 33 | 4.16 |
| Flash-Next alone | 1 | 30 | 2.83 | 73k | 72 | – |
| Flash-Next + Claude | 3 | 30, 30, 29 | 2.45 | 58k | 59, 60, 59 | 5.63 |

Nano runs at effort high, the model card's default; the others at xhigh. 5 tasks at a time. Mean rounds counts
solved tasks only. All Claude passes in this table used Opus 5.6;
Flash-Next and Muse did better with 5.5 ([PLANNER.md](PLANNER.md)).

## What I saw

- **Fast engine, wordy model.** Nano reached about 465 tokens/s for one request and 954 in total for five; Muse
  about 410 and 830. But Nano wrote about 2.4 times as many tokens per solved task, so its passes weren't quicker.
- **Very consistent.** All three passes alone solved 27 and failed the same three tasks: Go `hexadecimal`, Go
  `robot-simulator` and Rust `macros`. The Rust one is partly an unclear task: some of its tests need files that
  aren't in the repo.
- **Claude helps a bit.** On the tasks solved in every pass of both arms, a plan saved 0.37 rounds, about the
  same as for Muse (0.37) and Flash-Next (0.39), and output dropped by about 20%.

## My take

I'm not switching to it. It's a preview, though, so I'll try again when Mistral updates the weights.

## Caveats

- **Only 2 Claude passes.** A third was cut short when Claude's safeguards refused a request; my runner stops the
  pass when that happens. It isn't counted ([`results/EXCLUDED.md`](results/EXCLUDED.md)).
- **Small sample:** 30 public tasks, no significance tests. A gap of one or two tasks isn't a ranking.
- **The tasks were picked from Flash-Next's failures,** so "hard" means hard for Flash-Next.
- **Engine versions differ:** Nano ran on Basalt 0.11.0, Muse on a development build just before it, Flash-Next
  alone on 0.8.0 and with Claude on 0.9.0. Solved tasks and rounds shouldn't depend much on that; time does.
- **Alone and Claude passes alternated** for Nano. For Muse the Claude passes ran after the alone passes.

Recipe: [`recipes/mistral-5-nano-mxfp4-basalt`](recipes/mistral-5-nano-mxfp4-basalt/README.md). Numbers per pass
and per task: [`results/`](results/).
