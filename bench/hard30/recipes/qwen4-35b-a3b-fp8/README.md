# Qwen4-35B-A3B (official FP8)

| | |
|---|---|
| Image | `vllm/vllm-openai:qwen4` (mutable tag), digest `sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286`; engine `v0.1.dev26393+gf247de72b` |
| Checkpoint | `Qwen/Qwen4-35B-A3B-FP8` @ `7e689cc8aa1658cac9c3186dacd502852f312385` (the official FP8, the first build available when the bench ran) |
| Quant | FP8, block 128x128 |
| Spec decode | built-in MTP, k=3, `index_share_for_mtp_iteration` |
| KV cache | fp8, plus `indexer_kv_dtype` fp8 |
| max-model-len | 1,048,576 (KV pool at boot: 4,349,418 tokens) |
| Parsers | `qwen4` reasoning, `qwen4` tool calls |
| Chat template | stock (the checkpoint's own) |
| Sampling | none set; the checkpoint's `generation_config.json` (temperature 1.0, top_p 0.95, top_k 20) |

Run: `MODELS=/path/to/models ./serve.sh`

## Effort

Native levels: xhigh, high, low, off; default high. The bench ran high (main arm) and xhigh (alone only).
The bench client sets the effort per request.
