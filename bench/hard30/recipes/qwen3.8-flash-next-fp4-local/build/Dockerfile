# Test image: stock vLLM v0.33.0 + #64739 (nested safetensors shards) + #64312 (CSF NVFP4 scales).
# + #64869 (WeightsMapper.weights_transforms, models/utils.py only), which #64312 needs and v0.33.0 lacks.
# Python-only overlay; both PRs applied cleanly to the v0.33.0 tag. See SOURCES.txt.
FROM vllm/vllm-openai:v0.33.0
COPY overlay/vllm/ /tmp/overlay/vllm/
RUN SP=$(python3 -c "import vllm,os;print(os.path.dirname(vllm.__file__))") && cp -r /tmp/overlay/vllm/. "$SP"/ && rm -rf /tmp/overlay
COPY tests/ /opt/pr-tests/
