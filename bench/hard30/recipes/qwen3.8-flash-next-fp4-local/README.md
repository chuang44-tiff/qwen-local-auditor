# Qwen3.8-Flash-Next FP4-Local (524k via YaRN x2)

| | |
|---|---|
| Image | local build `vllm-flashnext:v0.33.0-fp4local-test` = `vllm/vllm-openai:v0.33.0` (digest `sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e`) + three unmerged/unreleased upstream changes, Python files only. No registry digest exists; the local image id was `sha256:e60ee74a7301d39cd79b03f6ccd144876505f0464810c55838741395385aa2cc`. |
| Checkpoint | `nvidia/Qwen3.8-Flash-Next-FP4-Local` @ `b9ce18a6887e18c089fdea8509a33e63429a3300`, served from a YaRN x2 folder (below) |
| Quant | NVFP4 (ModelOpt) |
| Spec decode | the checkpoint's own MTP head, k=2 |
| KV cache | fp8, plus `indexer_kv_dtype` fp8 |
| max-model-len | 524,288 (KV pool at boot: about 1.0M tokens) |
| Parsers | `qwen3` reasoning, `qwen3_xml` tool calls |
| Env | `VLLM_USE_V2_MODEL_RUNNER=1 VLLM_PLE_CPU_OFFLOAD=1 VLLM_PLE_OFFLOAD_READY_TIMEOUT=900 VLLM_SPARSE_INDEXER_MAX_LOGITS_MB=512` |
| Sampling | none set; the checkpoint's `generation_config.json` (temperature 1.0, top_p 0.95, top_k 20) |

The PLE CPU offload variables put the model's large n-gram table in host RAM; the box had 125 GiB.
Run: `MODELS=/path/to/models ./serve.sh` after the two steps in the header of `serve.sh`.

## The image build (`build/`)

`v0.33.0` plus these upstream changes, applied as a Python-only overlay (`build/Dockerfile`, sources in
`build/SOURCES.txt`):

| Change | Upstream | Files |
|---|---|---|
| nested safetensors shards | vllm-project/vllm#64739 (`763c900`, unmerged at build time) | `default_loader.py`, `weight_cache/protocol.py` |
| NVFP4 scales encoding (CSF) | vllm-project/vllm#64312 (`e9b2312`) | `modelopt.py`, `nvfp4_utils.py` |
| `WeightsMapper.weights_transforms`, needed by #64312 and missing in v0.33.0 | vllm-project/vllm#64869 (`87cb835`), `models/utils.py` only | `models/utils.py` |

`build/overlay/` holds the patched files (vLLM source, Apache-2.0, copyright the vLLM project) and `build/*.diff`
the upstream diffs. `build/tests/` has the two unit-test files from the PRs.

```bash
docker build -t vllm-flashnext:v0.33.0-fp4local-test build/
```

## YaRN x2 (`yarn2x-config.diff`)

The served folder is a folder of symlinks to the checkpoint with its own `config.json`, changed in two places:
`max_position_embeddings` 262144 -> 524288, and the rope parameters `rope_type` "default" -> "yarn" with
`factor` 2.0 and `original_max_position_embeddings` 262144. `make-yarn-dir.sh SRC DST` builds it
(its `config.json` is byte-identical to the one served in the bench). Weights are untouched.

## Chat template (patched)

`templates/chat_template.inline-as-user.jinja` is the checkpoint's template with one change: a system message
that is not at the start of the conversation is rendered in place as a user turn (text verbatim) instead of
raising an error (`templates/chat_template.inline-as-user.diff`; sha256
`febf0799bb54ef332a2c670e6498e3f491119033c3875261885d52e95a4c48cc`). Conversations without later system
messages render byte-identically to the stock template. It exists because Claude Code inserts system
reminders mid-conversation.

## Effort

The template accepts xhigh (default), medium and low, and rejects "high". The bench ran xhigh. The bench
client sets the effort per request.
