# Qwen3.8-27B (NVFP4) + DFlash2

| | |
|---|---|
| Image | `vllm/vllm-openai:v0.33.0`, digest `sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e` |
| Checkpoint | `RedHatAI/Qwen3.8-27B-NVFP4` @ `7b0859658aee60bd7f7004a9d7da4607bcd8c20c` (folder name used: `Qwen3.8-27B-NVFP4-RedHat`) |
| Quant | NVFP4 MLP + FP8 attention |
| Drafter | `incoai/Qwen3.8-27B-DFlash2` @ `50307d4c4cde6860d4eee73e2547cd786fe8e8a4`, DFlash, k=7 |
| KV cache | fp8 |
| max-model-len | 262,144 (KV pool at boot: 1,352,592 tokens) |
| Parsers | `qwen3` reasoning, `qwen3_xml` tool calls |
| Sampling | none set; vLLM used the checkpoint's `generation_config.json` (temperature 1.0, top_p 0.95, top_k 20) |

Run: `MODELS=/path/to/models ./serve.sh`

## Chat template (patched)

`chat_template.27b-none.jinja` is the checkpoint's `chat_template.jinja` plus these changes
(`chat_template.27b-none.diff` is the full diff; sha256 `bb0256229159d68abcfcc5aeb50b5e6186d3349fcd9237e3c58b298e5d100290`):

- Effort mapping: `reasoning_effort: "none"` turns thinking off, and `"high"` is mapped to `"xhigh"`.
  The accepted efforts are xhigh (default), medium, low and none. There is no separate "high" arm for this model.
- A set of general fixes taken from an Unsloth-style template: leading `system`/`developer` messages are merged
  into one system block, and a non-leading system message raises an error; tool calls without a function name
  raise an error; tool-call arguments must be an object (a JSON string is rejected with an error).

The file's own header comment only mentions the `none` change; the diff is the authority.

## Effort

Server default: `--default-chat-template-kwargs '{"enable_thinking": true, "reasoning_effort": "medium"}'`.
The bench sets the effort per request (`QWEN_EFFORT`): xhigh (the main arm) and medium.
