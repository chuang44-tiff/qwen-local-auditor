#!/usr/bin/env bash
# Qwen3.8-27B (RedHatAI NVFP4) + DFlash2 drafter, as benchmarked. Test servers ran on :8002.
# MODELS = directory that holds the checkpoint folders (mounted read-only at /models).
set -euo pipefail
: "${MODELS:?set MODELS to the directory that holds the checkpoint folders}"
HERE=$(cd "$(dirname "$0")" && pwd)
PORT=${PORT:-8002}
# vllm/vllm-openai:v0.33.0, pinned by digest
IMAGE=vllm/vllm-openai@sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e
docker run -d --name qwen27b-bench --gpus all --ipc=host -p "$PORT":8000 \
  -v vllm-cache-27b-v033:/root/.cache -v "$MODELS":/models:ro \
  -v "$HERE/chat_template.27b-none.jinja":/chat_template.jinja:ro \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_DATASETS_OFFLINE=1 -e VLLM_DO_NOT_TRACK=1 \
  "$IMAGE" \
  --model /models/Qwen3.8-27B-NVFP4-RedHat --served-model-name Qwen3.8-27B --trust-remote-code \
  --max-model-len 262144 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 \
  --kv-cache-dtype fp8 --enable-prefix-caching --reasoning-parser qwen3 --enable-auto-tool-choice \
  --tool-call-parser qwen3_xml \
  --default-chat-template-kwargs '{"enable_thinking": true, "reasoning_effort": "medium"}' \
  --chat-template /chat_template.jinja \
  --speculative-config '{"method":"dflash","model":"/models/Qwen3.8-27B-DFlash2","num_speculative_tokens":7}' \
  --enable-prompt-tokens-details
