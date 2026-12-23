# Hard-30 bench: Qwen4-35B-A3B, Qwen3.8-27B, Qwen3.8-Flash-Next, Inkling 2 Mini, alone and with Claude planning

The kit, per-pass results and vLLM recipes behind a Reddit post. One RTX PRO 6000 Blackwell 96 GB, one agent
harness, 30 hard tasks from the Aider polyglot set, 3 full passes per setup. Each model ran alone, then
with Claude Opus writing a plan before the first edit and answering questions through a read-only advisor tool.
This is what I saw on my tasks, not a verdict on the model cards.


The write-up with the findings and my take: [WRITEUP.md](WRITEUP.md).

**Update 2026-12-22: Muse Glimmer 1.5 30B.** 28.3 of 30 alone at about half of Flash-Next's output tokens:
[MUSE.md](MUSE.md). It ran on a different engine (Basalt), so it has its own
table there.

**Update 2026-12-23: Mistral 5 Nano, and Opus 5.5 vs 5.6.** Nano is fast but wordy, 27 of 30 alone:
[NANO.md](NANO.md). As a planner for Flash-Next and Muse, Opus 5.5 saved two to three times as many rounds as 5.6. Part
of that may come from 5.5 giving more hints about these public exercises: [PLANNER.md](PLANNER.md). The first round
below used Opus 5.5, so the same caution applies to it.

Everything below is the first round (four models, 32 passes, vLLM) unless it says otherwise.

![Rounds to pass and minutes per run, alone vs with Claude](claude-in-the-loop.png)

## Results

Mean over passes; times are medians. "Solved" is out of 30, with (mean, range). "Mean rounds" counts solved
tasks only. "unsolved=7" counts a miss as 7 rounds. Tokens are the local-model tokens the harness reports.
Pass wall time is for 5 tasks at a time on one card. Claude $ is what the Claude calls (plan and ask) reported.

| Arm | passes | solved (mean, range) | mean rounds (mean of passes, range) | unsolved=7 mean | tokens/solved k | pass wall min (median) | min/solved (median) | Claude $/pass |
|---|---|---|---|---|---|---|---|---|
| Flash-Next alone (xhigh) | 3 | 29.3 (29-30) | 2.94 (2.80-3.07) | 3.03 | 96 | 82 | 2.8 | 0.00 |
| Flash-Next + Claude (xhigh) | 3 | 29.7 (29-30) | 2.02 (1.83-2.17) | 2.08 | 93 | 63 | 2.1 | 5.00 |
| Qwen4 alone (high) | 3 | 26.3 (25-27) | 3.09 (2.93-3.19) | 3.57 | 368 | 266 | 9.9 | 0.00 |
| Qwen4 + Claude (high) | 3 | 29.7 (29-30) | 2.43 (2.23-2.73) | 2.48 | 182 | 120 | 4.1 | 3.88 |
| Qwen4 alone (xhigh) | 2 | 25.0 (23-27) | 2.99 (2.91-3.07) | 3.67 | 394 | 319 | 13.0 | 0.00 |
| Inkling alone (high) | 3 | 25.0 (24-27) | 3.37 (3.25-3.46) | 3.98 | 101 | 78 | 3.2 | 0.00 |
| Inkling alone (xhigh) | 3 | 25.0 (24-26) | 3.53 (3.48-3.58) | 4.11 | 127 | 138 | 5.3 | 0.00 |
| Inkling + Claude (high) | 3 | 28.3 (27-29) | 2.48 (2.45-2.52) | 2.73 | 69 | 65 | 2.4 | 3.83 |
| 27B alone (xhigh) | 3 | 28.7 (28-29) | 3.04 (2.93-3.14) | 3.21 | 102 | 102 | 3.5 | 0.00 |
| 27B alone (medium) | 3 | 27.3 (26-28) | 3.18 (3.12-3.29) | 3.52 | 95 | 84 | 3.0 | 0.00 |
| 27B + Claude (xhigh) | 3 | 29.3 (29-30) | 2.41 (2.34-2.50) | 2.51 | 98 | 107 | 3.7 | 3.73 |

Per-pass rows: [`results/per_pass.csv`](results/per_pass.csv) (and `.json`); per-task rows:
[`results/per_task.csv`](results/per_task.csv). Passes left out, and why: [`results/EXCLUDED.md`](results/EXCLUDED.md).

## Output tokens

"tokens/solved" above is what the harness reports for the main session: its output plus the input the server
did not have cached. It depends on the engine's cache and leaves subagents out. `per_pass.csv` now also has
`output_per_solved_k`: only the tokens the model wrote, subagents included, counted from the client's
transcripts. It is the better column for comparing models:

| Arm | Output tokens per solved, k (mean of passes) |
|---|---:|
| Muse alone / + Opus 5.5 / + Opus 5.6 (Basalt) | 39 / 32 / 37 |
| Nano alone / + Claude (Basalt) | 92 / 73 |
| Flash-Next alone (Basalt, 1 pass) / + Opus 5.5 / + Opus 5.6 | 73 / 56 / 58 |
| Flash-Next alone / + Claude | 82 / 57 |
| 27B alone (xhigh) / + Claude | 93 / 88 |
| Inkling alone (high) / + Claude | 103 / 70 |
| Qwen4 alone (high) / + Claude | 375 / 157 |

Qwen4 still writes far more than the rest. Two things look different from the first-round table: Flash-Next
writes less than the 27B and Inkling instead of about the same, and a Claude plan cuts its output by about 30%
(82k to 57k), where the old column showed almost no change (96k to 93k). A few Qwen4 and Inkling rounds have no
recorded session, so their numbers may be slightly low.

## Reading the numbers

**Rounds on the same tasks.** Mean rounds counts solved tasks only, so an arm that solves more tasks is
averaged over a different, harder set. With Claude, Qwen4 solved 3.4 more tasks per pass, and some of those
took 4 or more rounds (cpp meetup, rust dot-dsl, go robot-simulator). Restricting each model to the tasks it
solved in every pass of both arms removes that effect, and the drop holds
([`results/matched_rounds.py`](results/matched_rounds.py)):

| Model | Tasks solved in every pass of both arms | Rounds alone | Rounds with Claude | Change |
|---|---|---|---|---|
| Flash-Next | 29 | 2.91 | 1.99 | -0.92 |
| Qwen4 | 23 | 2.99 | 2.29 | -0.70 |
| Inkling | 20 | 3.07 | 2.15 | -0.92 |
| 27B | 28 | 2.98 | 2.36 | -0.62 |

**Not interleaved.** The biggest confound. Every Claude arm ran after its alone arm, so drift in the harness
or the serving setup between runs would land on the 0.6-0.9 round improvement. What I know changed between
the two sides: the Flash-Next + Claude passes ran on Claude Code 2.1.337 instead of 2.1.335; `run-all-r6.sh`
was edited on 2026-12-05 to point its metrics logger at the test server's port (logging only, no effect on
tasks). What did not change: server images and arguments (each `serve.sh` matches the recorded arguments of
every run), the weights (hashes in `weights/`), the qla build and the hidden-test grader (its timeout was added
after the last counted pass). Unknown drift cannot be ruled out; an interleaved re-run (alone and Claude
passes alternating) is the fix.

**Tokens are a cost too.** Rounds alone hide what each round costs. Qwen4 alone wrote 3.8x Flash-Next's local
tokens per solved task (368k vs 96k), and that cost only looks free because the GPU is local: it shows up as
wall time and electricity. As an upper bound from the 550 W power cap (power draw was not logged), one solved
task costs at most about 26 Wh of GPU time for Flash-Next, 29 Wh for Inkling, 32 Wh for the 27B and 91 Wh for
Qwen4 alone (38 Wh for Qwen4 with Claude).

## What is here

| Path | Contents |
|---|---|
| `bench/` | the runner scripts, the 30-task list, `score_rounds.py`, env vars and the per-task command ([`bench/README.md`](bench/README.md)) |
| `results/` | per-pass and per-task CSV/JSON (numbers only), the script that makes them, excluded passes |
| `recipes/` | one folder per model: `serve.sh` with the exact docker command, image digest, checkpoint, spec decode, effort notes; the patched chat templates; the Flash-Next image build and the YaRN x2 config change |
| `weights/` | HF revisions and per-file SHA-256 of every checkpoint (66 files) |

No transcripts, model outputs, reasoning text or task workspaces are included; result files carry only
scores, counts, tokens, wall times and Claude cost.

## How to reproduce

1. Get the checkpoints at the revisions in [`weights/README.md`](weights/README.md) and check them with
   `sha256sum -c`.
2. Start one server from `recipes/<model>/serve.sh` (`MODELS=/path/to/models`). Flash-Next needs its image
   build and YaRN folder first (`recipes/qwen3.8-flash-next-fp4-local/README.md`). One model at a time; the
   four vLLM servers run at 5 seats and 0.95 GPU memory utilization.
3. Set up the harness: qla, this repository (current `main`; see the note below),
   Claude Code 2.1.335, and the task data and Gradle home described in [`bench/README.md`](bench/README.md).
4. Set the environment variables for the arm (`bench/README.md`) and run `bench/ud/run-all-r6.sh` three times.
5. Score each pass with `python3 bench/score_rounds.py <result dir>`.

Harness: Claude Code is the client for the local model, driven by qla's `qwen-agent --until-done`
(a pre-release build, commit `bbf4166` of 2026-10-18, which was never published; the `--plan`, `--advisor` and `QWEN_ADVISOR_TOOLS=plan,ask` features it used ship in the public release, so a re-run on current `main` uses the same loop but newer code). Per task: up to 6 rounds, 5400 s; the hidden tests run in a fresh
container after each round and failures go into the next prompt. Claude arms use `--advisor opus
--advisor-triggers none --plan opus` with a fair-play system prompt (`bench/ud/fairplay-claude.sh`). `opus` meant
Opus 5.5 at the time; type `claude-opus-5-5` to get the same model now.

## Setup details

- Hardware: 1x NVIDIA RTX PRO 6000 Blackwell Workstation Edition 96 GB, power limit 550 W (card default
  600 W), driver 595.84, CUDA 13.2; AMD Ryzen 9 5900X, 125 GiB RAM, Ubuntu 24.04.5, Linux 7.0.0-44.
- The four vLLM servers share: `--trust-remote-code --max-num-seqs 5 --max-num-batched-tokens 8192
  --gpu-memory-utilization 0.95 --kv-cache-dtype fp8 --enable-prefix-caching --enable-auto-tool-choice
  --enable-prompt-tokens-details`, docker `--gpus all --ipc=host`, offline env, models mounted read-only.
- Sampling: no flags; vLLM used each checkpoint's `generation_config.json`.
- Tasks: the 30 are the tasks Qwen3.8-Flash-Next failed most often in October (3 full runs of all 225 Aider
  polyglot exercises, plus 5 more runs of the failures). "Hard" means hard for Flash-Next in that
  harness, not hard in general. Task containers have an 8 GB memory cap and GitHub, GitLab, Bitbucket, Hugging Face,
  exercism and CDN domains blocked (`bench/compose-host.yaml`); other internet access was not blocked.

| | Qwen3.8-27B | Qwen4-35B-A3B | Inkling 2 Mini | Qwen3.8-Flash-Next |
|---|---|---|---|---|
| Recipe | `recipes/qwen3.8-27b-nvfp4-dflash2` | `recipes/qwen4-35b-a3b-fp8` | `recipes/inkling-2-mini` | `recipes/qwen3.8-flash-next-fp4-local` |
| Spec decode | DFlash2 drafter, k=7 | MTP, k=3 | DSpark, k=7 | MTP, k=2 |
| max-model-len | 262,144 | 1,048,576 | 524,288 | 524,288 |
| Chat template | patched (effort mapping, merged system messages) | stock | stock | patched (later system messages rendered as user turns) |

Effort names are not comparable across models: each template maps them differently (Inkling high = 0.9,
xhigh = 0.99; the 27B template maps high to xhigh; Flash-Next's template does not accept "high").

## Caveats

- Small sample: 3 passes per arm (2 for Qwen4 xhigh), 30 tasks, one harness, one GPU. Pass-to-pass spread is
  visible. No significance tests were run.
- Mean rounds counts solved tasks only, so arms that solve fewer tasks look better on it than they are;
  the "unsolved=7" column corrects for that.
- Not interleaved: arms ran back to back over 2026-12-04..08 (UTC), and for every compared pair the Claude
  arm ran after the alone arm (see Reading the numbers).
- Claude Code version: the Flash-Next + Claude passes ran on 2.1.337 (auto-update), every other arm on 2.1.335.
- Context differs per model: the 27B uses 262k context / 196k autocompact, the others 524k / 393k.
- Effort differs per model: Flash-Next and the 27B at xhigh, Qwen4 and Inkling at high, in both the alone and
  the Claude arms. Extra alone arms: Qwen4 and Inkling at xhigh, the 27B at medium.
- Wall time mixes model and serving stack (each server's spec decoding and quant).
- The hidden tests are the truth; the local model never sees them. Claude is told not to reproduce benchmark
  tests or reference solutions from memory, but these are public exercises, so contamination cannot be ruled
  out for any model, local or Claude.
- One Qwen4 alone (high) pass hung for about 10 h on an infinite-loop test the model wrote, because the hidden-test
  check had no timeout; it counts as 25/30 and its wall time is left out of the medians
  (details in `results/EXCLUDED.md`).
- Flash-Next has the home advantage: it is the production server (patched template, unmerged vLLM PRs), and
  the tasks were picked from its failures.
- The Flash-Next image contains upstream PRs that were unmerged when it was built; it cannot be pulled
  from a registry and has to be built locally.

## Licence

MIT (the repository's [LICENSE](../../LICENSE)), except the vLLM-derived files under `recipes/qwen3.8-flash-next-fp4-local/build/`
(Apache-2.0, copyright the vLLM project). Checkpoints and templates derived from them keep their own licences.
