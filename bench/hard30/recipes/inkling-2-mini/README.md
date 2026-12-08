# Inkling 2 Mini

| | |
|---|---|
| Image | same as Qwen4: `vllm/vllm-openai:qwen4`, digest `sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286` |
| Checkpoint | `thinkingmachines/Inkling-2-Mini` @ `fcd43a4241eb71e9f56f5f4d4bb125438cc613d9` |
| Quant | official NVFP4 + MXFP8 mix |
| Spec decode | DSpark from the checkpoint itself (`mtp.safetensors`), k=7 |
| KV cache | fp8 |
| max-model-len | 524,288 (KV pool at boot: 1,494,425 tokens) |
| Parsers | `inkling` reasoning, `inkling` tool calls |
| Chat template | stock (the checkpoint's own) |
| Sampling | none set; the checkpoint's `generation_config.json` (temperature 1.0) |

Run: `MODELS=/path/to/models ./serve.sh`

## Effort

Numeric, set by the template: low 0.2, medium 0.7, high 0.9, xhigh 0.99. The bench ran high (main arm) and
xhigh (alone only). The bench client sets the effort per request.
