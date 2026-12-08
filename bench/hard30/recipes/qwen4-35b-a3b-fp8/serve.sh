#!/usr/bin/env bash
# Qwen4-35B-A3B official FP8, as benchmarked (stock chat template, MTP k=3). Test servers ran on :8002.
set -euo pipefail
: "${MODELS:?set MODELS to the directory that holds the checkpoint folders}"
PORT=${PORT:-8002}
# vllm/vllm-openai:qwen4 (a mutable tag), pinned by digest
IMAGE=vllm/vllm-openai@sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286
docker run -d --name qwen4-bench --gpus all --ipc=host -p "$PORT":8000 \
  -v vllm-cache-qwen4:/root/.cache -v "$MODELS":/models:ro \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_DATASETS_OFFLINE=1 -e VLLM_DO_NOT_TRACK=1 \
  "$IMAGE" \
  --model /models/Qwen4-35B-A3B-FP8 --served-model-name Qwen4-35B-A3B --trust-remote-code \
  --max-model-len 1048576 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 \
  --kv-cache-dtype fp8 --attention-config '{"indexer_kv_dtype":"fp8"}' --enable-prefix-caching \
  --reasoning-parser qwen4 --enable-auto-tool-choice --tool-call-parser qwen4 \
  --enable-prompt-tokens-details \
  --speculative-config '{"method":"mtp","num_speculative_tokens":3,"index_share_for_mtp_iteration":true}'
