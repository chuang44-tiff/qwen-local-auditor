#!/bin/bash
# Mistral 5 Nano (preview, MXFP4) on Basalt 0.11.0. Usage: MODELS=/path/to/models BASALT=/path/to/basalt-v0.11.0-linux-x64 ./serve.sh
# Localhost only. The release needs the CUDA 13 BLAS libraries on LD_LIBRARY_PATH, see README.md.
cd "${BASALT:?}" || exit 1
exec bin/basalt serve "${MODELS:?}"/Mistral-5-Nano-Basalt/Mistral-5-Nano-Preview-MXFP4.basalt \
  --host 127.0.0.1 --port 8002 --alias Mistral-5-Nano --kv int8 --max-running 8 --max-context 262144 --kv-pool on \
  --ram-reserve-mib 16384 --fit-max-tokens --vision dynamic \
  --conversation-cache-mib 24576 --conversation-cache-slots 32 \
  --reasoning-effort high --temperature 1.0 --top-p 1.0 --min-p 0.005
