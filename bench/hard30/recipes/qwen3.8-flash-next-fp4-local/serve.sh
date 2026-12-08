#!/usr/bin/env bash
# Qwen3.8-Flash-Next FP4-Local at 524,288 context (YaRN x2), as deployed on :8001 for the bench.
# Needs the locally built image (build/Dockerfile) and the YaRN folder (make-yarn-dir.sh).
#   docker build -t vllm-flashnext:v0.33.0-fp4local-test build/
#   ./make-yarn-dir.sh "$MODELS/Qwen3.8-Flash-Next-FP4-Local" "$MODELS/Qwen3.8-Flash-Next-FP4-Local-yarn2x"
# The production container also ran with --restart unless-stopped (left out here).
set -euo pipefail
: "${MODELS:?set MODELS to the directory that holds the checkpoint folders}"
HERE=$(cd "$(dirname "$0")" && pwd)
PORT=${PORT:-8001}
IMAGE=vllm-flashnext:v0.33.0-fp4local-test
docker run -d --name flashnext-vllm --gpus all --ipc=host -p "$PORT":8000 \
  -v vllm-cache-v033-test:/root/.cache -v "$MODELS":/models:ro \
  -v "$HERE/templates/chat_template.inline-as-user.jinja":/chat_template.jinja:ro \
  -e VLLM_USE_V2_MODEL_RUNNER=1 -e VLLM_PLE_CPU_OFFLOAD=1 -e VLLM_PLE_OFFLOAD_READY_TIMEOUT=900 \
  -e VLLM_SPARSE_INDEXER_MAX_LOGITS_MB=512 \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_DATASETS_OFFLINE=1 -e VLLM_DO_NOT_TRACK=1 \
  "$IMAGE" \
  --model /models/Qwen3.8-Flash-Next-FP4-Local-yarn2x --served-model-name Qwen3.8-Flash-Next --trust-remote-code \
  --max-model-len 524288 --max-num-seqs 5 --max-num-batched-tokens 8192 --gpu-memory-utilization 0.95 \
  --kv-cache-dtype fp8 --enable-prefix-caching --reasoning-parser qwen3 --enable-auto-tool-choice \
  --tool-call-parser qwen3_xml \
  --speculative-config '{"method":"mtp","num_speculative_tokens":2}' \
  --chat-template /chat_template.jinja \
  --attention-config '{"indexer_kv_dtype":"fp8"}' --enable-prompt-tokens-details
