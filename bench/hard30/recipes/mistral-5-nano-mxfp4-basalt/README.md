# Mistral 5 Nano (preview, MXFP4) on Basalt

| | |
|---|---|
| Engine | [Basalt](https://github.com/jesdga95/basalt) 0.11.0 release archive (linux-x64) |
| Model file | `jesdga/Mistral-5-Nano-Basalt` @ `3a5683425369909fd2b9cb48fb8793567c6e156b`, `Mistral-5-Nano-Preview-MXFP4.basalt` |
| Original | `mistralai/NemoChonk-Nano-95B-A7B-Preview` |
| KV cache | int8 |
| Context | 262,144 tokens |
| Client | `QWEN_CTX=262144 QWEN_AUTOCOMPACT=130000 QWEN_EFFORT=high` |
| Sampling | the model card's: temperature 1.0, top_p 1.0, min_p 0.005 |
| Effort | high (the card's default; max exists and was tried once, see [`results/EXCLUDED.md`](../../results/EXCLUDED.md)) |

Unpack the release, put the CUDA 13 BLAS libraries on `LD_LIBRARY_PATH` (I use the ones from NVIDIA's pip
packages), then `MODELS=... BASALT=... ./serve.sh`.
