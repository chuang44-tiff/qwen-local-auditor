# Weights

Each checkpoint was downloaded from Hugging Face at one revision. On 2026-12-07 every weight file on the
bench machine was hashed with `sha256sum`, and all 60 of the first five folders match the SHA-256 that Hugging Face publishes for that
file (the LFS etag), so the weights used are byte-identical to the public files at these revisions.
The only change to any checkpoint: Flash-Next is served from a folder with a modified `config.json`
(YaRN x2, 524k context); its weights are untouched (see `recipes/qwen3.8-flash-next-fp4-local/`).

| Folder | HF repo | Revision | Weight files |
|---|---|---|---|
| `Qwen3.8-27B-NVFP4-RedHat` | `RedHatAI/Qwen3.8-27B-NVFP4` | `7b0859658aee60bd7f7004a9d7da4607bcd8c20c` | 3 |
| `Qwen3.8-27B-DFlash2` | `incoai/Qwen3.8-27B-DFlash2` | `50307d4c4cde6860d4eee73e2547cd786fe8e8a4` | 1 |
| `Qwen4-35B-A3B-FP8` | `Qwen/Qwen4-35B-A3B-FP8` (official FP8) | `7e689cc8aa1658cac9c3186dacd502852f312385` | 33 |
| `Inkling-2-Mini` | `thinkingmachines/Inkling-2-Mini` | `fcd43a4241eb71e9f56f5f4d4bb125438cc613d9` | 2 |
| `Qwen3.8-Flash-Next-FP4-Local` | `nvidia/Qwen3.8-Flash-Next-FP4-Local` | `b9ce18a6887e18c089fdea8509a33e63429a3300` | 21 |
| `Muse-Glimmer-1.5-30B-NVFP4` | `meta-models/Muse-Glimmer-1.5-30B-NVFP4` | `10be8b0abc62ea899ac715f7d9ad29517b203604` | 5 |
| `Muse-Glimmer-1.5-30B-NVFP4-assistant` | `meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant` | `29586efd3008f8df8f0c6fd573ec283e3cd85e43` | 1 |

The six Muse files were hashed on 2026-12-22 and also match. Basalt serves both models from a converted file
(see `recipes/muse-glimmer-1.5-nvfp4-basalt/`).

Verify a download (the file names are relative to the checkpoint folder; Flash-Next's weights are under
`tensors/`):

```bash
cd "$MODELS/Qwen4-35B-A3B-FP8" && sha256sum -c /path/to/this/repo/weights/Qwen4-35B-A3B-FP8/SHA256SUMS
```
