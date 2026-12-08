#!/usr/bin/env bash
# Build the YaRN x2 model folder served by serve.sh: every entry of the nvidia checkpoint folder is a
# symlink, except config.json, which is a copy changed in exactly two places (see yarn2x-config.diff):
#   max_position_embeddings 262144 -> 524288
#   rope parameters: rope_type "default" -> "yarn", plus factor 2.0 and original_max_position_embeddings 262144
# The weights are untouched.
# usage: make-yarn-dir.sh SRC_DIR DST_DIR     (SRC_DIR = .../Qwen3.8-Flash-Next-FP4-Local)
set -euo pipefail
SRC=$(cd "${1:?source checkpoint dir}" && pwd); DST=${2:?destination dir}
mkdir -p "$DST"
for p in "$SRC"/* "$SRC"/.[!.]*; do
  n=$(basename "$p"); [ "$n" = config.json ] && continue
  ln -sfn "$(realpath --relative-to="$DST" "$p")" "$DST/$n"
done
python3 - "$SRC/config.json" "$DST/config.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
t = c["text_config"] if "text_config" in c and "max_position_embeddings" in c["text_config"] else c
assert t["max_position_embeddings"] == 262144
t["max_position_embeddings"] = 524288
rp = next(v for k, v in t.items() if isinstance(v, dict) and v.get("rope_type") == "default")
rp.update({"rope_type": "yarn", "factor": 2.0, "original_max_position_embeddings": 262144})
json.dump(c, open(sys.argv[2], "w"), indent=2)
PY
