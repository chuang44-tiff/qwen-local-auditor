#!/bin/bash
# Muse Glimmer 1.5 30B NVFP4 on Basalt. Usage: MODELS=/path/to/models [CTX=262144] ./serve.sh
# The image is built from the Basalt source, see README.md. Localhost only.
exec docker run --rm --name muse --gpus all --memory 70g --memory-swap 70g --ulimit memlock=-1 --shm-size 2g \
  -p 127.0.0.1:8002:8002 -v "${MODELS:?}":/models:ro --entrypoint basalt basalt-main:7b464b7 \
  serve /models/Muse-Glimmer-1.5-Basalt/Muse-Glimmer-1.5-30B-NVFP4.basalt --host 0.0.0.0 --port 8002 \
  --alias Muse-Glimmer-1.5 --kv int8 --max-running 8 --max-context "${CTX:-262144}" --kv-pool on \
  --ram-reserve-mib 16384 --fit-max-tokens --vision dynamic \
  --conversation-cache-mib 24576 --conversation-cache-slots 32 \
  --reasoning-effort xhigh --temperature 1.0 --top-p 0.95 --top-k 64
