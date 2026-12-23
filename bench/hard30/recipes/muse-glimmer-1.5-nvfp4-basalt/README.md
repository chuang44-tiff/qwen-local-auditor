# Muse Glimmer 1.5 30B (NVFP4) on Basalt

| | |
|---|---|
| Engine | [Basalt](https://github.com/jesdga95/basalt) `main` at `7b464b7274e017b09860ffa774bef4b0ef018c71` (unreleased, after 0.10.0) |
| Checkpoint | `meta-models/Muse-Glimmer-1.5-30B-NVFP4` @ `10be8b0abc62ea899ac715f7d9ad29517b203604` |
| Drafter | `meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant` @ `29586efd3008f8df8f0c6fd573ec283e3cd85e43` |
| KV cache | int8 |
| Context | server 262,144 tokens; 524,288 for Claude passes 2 and 3 |
| Client | `QWEN_CTX=262144 QWEN_AUTOCOMPACT=130000 QWEN_EFFORT=xhigh` |
| Sampling | the model card's: temperature 1.0, top_p 0.95, top_k 64 |
| Effort | xhigh (the model's default) |

Build the image and the model file, then serve:

```bash
git clone https://github.com/jesdga95/basalt && cd basalt
git checkout 7b464b7274e017b09860ffa774bef4b0ef018c71
docker build --build-arg BASALT_MODELS=museglimmer -t basalt-main:7b464b7 .   # builds Muse support only
mkdir -p "$MODELS/Muse-Glimmer-1.5-Basalt"
uv run python tools/convert/convert.py --checkpoint "$MODELS/Muse-Glimmer-1.5-30B-NVFP4" \
  --drafter "$MODELS/Muse-Glimmer-1.5-30B-NVFP4-assistant" \
  --out "$MODELS/Muse-Glimmer-1.5-Basalt/Muse-Glimmer-1.5-30B-NVFP4.basalt"
MODELS=$MODELS /path/to/this/folder/serve.sh
```

The file used in the bench was converted with the 0.10.0 converter; `convert.py --verify` reported the
release tensors byte-identical in it.

Claude passes 2 and 3 ran on the everyday server: same image and flags with `CTX=524288`, and other requests
could arrive during the run. Don't read anything into their wall times.

## The Flash-Next passes on Basalt

`ud-20261218T142526Z` is the one pass of Flash-Next alone on this engine, for a fairer comparison of time and tokens:
Basalt 0.8.0 release, the same FP4-Local weights as the vLLM passes (converted), `--kv int8 --max-running 5
--max-context 262144 --kv-pool on --ram-reserve-mib 16384 --fit-max-tokens`, client `QWEN_CTX=262144
QWEN_AUTOCOMPACT=196608 QWEN_EFFORT=xhigh`.

The six Claude passes of 2026-12-23 ([PLANNER.md](../../PLANNER.md)) used the same weights and client settings on
Basalt 0.9.0, with the everyday server's flags: `--kv int8 --max-running 8 --max-context 524288 --rope-scaling yarn
--rope-scale 2 --yarn-orig-ctx 262144 --kv-pool on --ram-reserve-mib 16384 --conversation-cache-mib 24576
--conversation-cache-slots 32 --fit-max-tokens --vision dynamic --mmap-experts`.
