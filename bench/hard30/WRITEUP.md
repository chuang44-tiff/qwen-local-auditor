# Qwen4 35B vs Qwen3.8 FN vs Qwen3.8 27B vs Inkling on 30 hard coding tasks, alone and with Claude planning (1x RTX PRO 6000, vLLM recipes)

One GPU, one agent harness, 30 hard Aider polyglot tasks, 3 full passes per setup. Each model ran alone, then with Claude Opus writing a plan and answering questions. This is what I saw on my tasks, not a verdict on the model cards.

![Rounds to pass and minutes per run, alone vs with Claude](claude-in-the-loop.png)

## TL;DR

- **Qwen4 thinks a lot.** Alone it used 368k local tokens per solved task, against 96-102k for Flash-Next, the 27B and Inkling. Its passes took 266 min, against 78-102 min for the others. It wasn't slow per token (about 600 tokens/s, as fast as any model here); it just wrote far more of them.
- **I prefer the 27B over Qwen4.** Alone it solved 28.7/30 (Qwen4: 26.3) at about a quarter of the tokens and less than half the time.
- **Claude in the loop helped the weaker models most.** Qwen4 went 26.3 → 29.7 solved and Inkling 25.0 → 28.3. Flash-Next and the 27B already solved 29-30; for them it meant fewer rounds and many more round-1 solves (Flash-Next 1.0 → 10.3 per pass). Cost: $3.73-5.00 of Opus per 30-task pass.
- **Read it with the caveats at the bottom:** 3 passes, no significance tests, public tasks.

## Setup

- RTX PRO 6000 Blackwell 96 GB (capped at 550 W), vLLM in docker, one model at a time, 5 tasks in parallel.
- **Models:**
  - `nvidia/Qwen3.8-Flash-Next-FP4-Local`, NVFP4 + YaRN x2. My daily driver.
  - `Qwen/Qwen4-35B-A3B-FP8`, the official FP8, which was the first build available when I ran this.
  - `RedHatAI/Qwen3.8-27B-NVFP4` with the `incoai/Qwen3.8-27B-DFlash2` drafter.
  - `thinkingmachines/Inkling-2-Mini`.
- **Sampling:** no sampling flags. vLLM used each checkpoint's `generation_config.json`: temperature 1.0 everywhere, and top_p 0.95 / top_k 20 for the three Qwens.
- **Chat templates:** the 27B and Flash-Next use patched templates (27B: effort mapping plus tool-call fixes; Flash-Next: later system messages as user turns). Qwen4 and Inkling run stock.
- **Tasks:** the 30 are the tasks Flash-Next failed most often in October (3 full runs of all 225 Aider polyglot exercises, plus 5 more runs of the failures). So "hard" means hard for Flash-Next.
- **Rounds:** each task gets up to 6 rounds. Hidden tests decide pass/fail; the model never sees them, and the failures are fed back after each round. These numbers are not comparable to the Aider leaderboard.
- **Claude arms:** Opus writes a plan before the first edit, and the local model can call it as a read-only advisor. A fair-play prompt tells it not to reproduce tests or reference solutions.

## Results (mean of 3 passes, median wall time)

| Arm | Solved /30 | Rounds (solved only) | Tokens per solved | Min per pass | Opus $/pass |
|---|---:|---:|---:|---:|---:|
| Flash-Next | 29.3 | 2.94 | 96k | 82 | – |
| Flash-Next + Claude | 29.7 | 2.02 | 93k | 63 | 5.00 |
| 27B (xhigh) | 28.7 | 3.04 | 102k | 102 | – |
| 27B + Claude | 29.3 | 2.41 | 98k | 107 | 3.73 |
| Qwen4 (high) | 26.3 | 3.09 | 368k | 266 | – |
| Qwen4 + Claude | 29.7 | 2.43 | 182k | 120 | 3.88 |
| Inkling (high) | 25.0 | 3.37 | 101k | 78 | – |
| Inkling + Claude | 28.3 | 2.48 | 69k | 65 | 3.83 |

**Per model with Claude:**
- **Flash-Next:** no tasks rescued, only faster convergence (82 → 63 min for about $5). If you run it, you may not need this.
- **Qwen4:** tokens per solved task halved, and 6 tasks went from "sometimes" to "every pass".
- **Inkling:** 7 tasks went to "every pass", while 2 Rust tasks got slightly worse.
- **27B:** fewer rounds, otherwise about the same, and 5 min slower per pass.

## Effort

- **Qwen4 xhigh vs high:** 394k vs 368k tokens per solved task, 319 vs 266 min, 25.0 vs 26.3 solved. That's 2 passes and the ranges overlap.
- **Inkling xhigh vs high:** same solved count, 127k vs 101k tokens, 138 vs 78 min.
- **27B:** xhigh beat medium a little (28.7 vs 27.3 solved).
- **Not tested:** I didn't run Qwen4 at `low` or `off`, so "thinks a lot" is about its default and above.

## My take

Qwen4 leads the coding benchmarks closest to these tasks on its own card (DeepSWE 61.8 vs Flash-Next 58.7, NL2Repo 51.7 vs 48.1), and Flash-Next leads several others. In an agent loop, though, I care about tokens and minutes per solved task, because that cost only looks free when the GPU is local: it shows up as wall time and electricity (at most about 91 Wh of GPU per solved task for Qwen4 alone vs 26 Wh for Flash-Next, bounded by the 550 W cap). Qwen4 at its default effort spent 3-4.6x Flash-Next's tokens per solved task across its passes. A Claude plan cut that in half, which suggests a lot of its thinking is spent working out an approach. For a local model I'd run without help, I'd pick the 27B: close to Flash-Next on solved tasks, predictable, and cheap in tokens. That's my opinion from 30 tasks, not a ranking.

## Caveats

- **Small sample:** 3 passes per setup (2 for Qwen4 xhigh) and no significance tests. The top setups sit at 29-30 of 30, so solved-count gaps between them are noise; the signal is in rounds, tokens and minutes.
- **The hung Qwen4 pass:** one Qwen4 alone pass hung for about 10 h on an infinite-loop test the model wrote, because my bench had no grading timeout (fixed since). It counts as 25/30, against 27 in each of the other two passes. Without it, Qwen4 alone is about 27.0 solved and 330k tokens per solved task, so the picture holds. Excluded passes and the reasons are in this folder.
- **Contamination:** these are public exercises. Opus is the likeliest model to have seen them, and the round-1 jump comes with its plan. The fair-play prompt tells it not to reproduce solutions, but I can't prove it complied.
- **Not interleaved (the biggest confound):** every Claude arm ran after its alone arm, so any drift in the harness or serving setup lands on the 0.6-0.9 round improvement. Known changes: the Flash-Next + Claude passes used a newer Claude Code (2.1.337 vs 2.1.335), and the runner's metrics logger got a port fix (logging only). Server images, arguments, weights and the grader did not change. An interleaved re-run would settle it.
- **Rounds on the same tasks:** mean rounds counts solved tasks only, and with Claude Qwen4 also solved harder tasks. On the tasks each model solved in every pass of both arms, the drop holds: Flash-Next 2.91 → 1.99, Qwen4 2.99 → 2.29, Inkling 3.07 → 2.15, 27B 2.98 → 2.36.
- **Flash-Next has the home advantage:** it's my production server (patched template, unmerged vLLM PRs), and the tasks were picked from its failures.
- **Context and effort differ per model:** the 27B ran with 262k context, the others 524k; Flash-Next and the 27B ran at xhigh, Qwen4 and Inkling at high.

## vLLM commands

All four run with docker `--gpus all --ipc=host`, offline, with models mounted at `/models`. Image digests, the Flash-Next image build, the patched templates and the weight hashes are in this folder.

```bash
# Qwen3.8-27B  (vllm/vllm-openai:v0.33.0)
--model /models/Qwen3.8-27B-NVFP4-RedHat --served-model-name Qwen3.8-27B --trust-remote-code --max-model-len 262144 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 --kv-cache-dtype fp8 --enable-prefix-caching --reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_xml --default-chat-template-kwargs '{"enable_thinking": true, "reasoning_effort": "medium"}' --chat-template /chat_template.jinja --speculative-config '{"method":"dflash","model":"/models/Qwen3.8-27B-DFlash2","num_speculative_tokens":7}' --enable-prompt-tokens-details

# Qwen4-35B-A3B  (vllm/vllm-openai:qwen4)
--model /models/Qwen4-35B-A3B-FP8 --served-model-name Qwen4-35B-A3B --trust-remote-code --max-model-len 1048576 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 --kv-cache-dtype fp8 --attention-config '{"indexer_kv_dtype":"fp8"}' --enable-prefix-caching --reasoning-parser qwen4 --enable-auto-tool-choice --tool-call-parser qwen4 --speculative-config '{"method":"mtp","num_speculative_tokens":3,"index_share_for_mtp_iteration":true}' --enable-prompt-tokens-details

# Inkling 2 Mini  (vllm/vllm-openai:qwen4)
--model /models/Inkling-2-Mini --served-model-name Inkling-2-Mini --trust-remote-code --max-model-len 524288 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 --kv-cache-dtype fp8 --enable-prefix-caching --reasoning-parser inkling --enable-auto-tool-choice --tool-call-parser inkling --enable-prompt-tokens-details --speculative-config '{"method":"dspark","model":"/models/Inkling-2-Mini","num_speculative_tokens":7}'

# Qwen3.8-Flash-Next  (local v0.33.0 build + PRs #64739 #64312 #64869)
--model /models/Qwen3.8-Flash-Next-FP4-Local-yarn2x --served-model-name Qwen3.8-Flash-Next --trust-remote-code --max-model-len 524288 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 --kv-cache-dtype fp8 --enable-prefix-caching --reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_xml --speculative-config '{"method":"mtp","num_speculative_tokens":2}' --chat-template /chat_template.jinja --attention-config '{"indexer_kv_dtype":"fp8"}' --enable-prompt-tokens-details
```

The harness is qla, this repository (Claude plan and advisor around a local model; see the [top-level README](../../README.md)). The bench kit, per-pass results and recipes are in this folder; see the [README](README.md).
