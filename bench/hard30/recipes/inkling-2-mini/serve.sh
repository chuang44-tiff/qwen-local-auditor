#!/usr/bin/env bash
# Inkling 2 Mini, as benchmarked (stock chat template, DSpark k=7 from the checkpoint's mtp.safetensors).
# Test servers ran on :8002. Same image as Qwen4.
set -euo pipefail
: "${MODELS:?set MODELS to the directory that holds the checkpoint folders}"
PORT=${PORT:-8002}
IMAGE=vllm/vllm-openai@sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286
docker run -d --name inkling-bench --gpus all --ipc=host -p "$PORT":8000 \
  -v vllm-cache-inkling:/root/.cache -v "$MODELS":/models:ro \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_DATASETS_OFFLINE=1 -e VLLM_DO_NOT_TRACK=1 \
  "$IMAGE" \
  --model /models/Inkling-2-Mini --served-model-name Inkling-2-Mini --trust-remote-code \
  --max-model-len 524288 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 \
  --kv-cache-dtype fp8 --enable-prefix-caching \
  --reasoning-parser inkling --enable-auto-tool-choice --tool-call-parser inkling \
  --enable-prompt-tokens-details \
  --speculative-config '{"method":"dspark","model":"/models/Inkling-2-Mini","num_speculative_tokens":7}'
