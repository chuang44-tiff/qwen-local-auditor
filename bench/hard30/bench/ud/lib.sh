# Shared helpers for the qwen-agent --until-done comparison (Aider protocol). Sourced.
BENCH="${BENCH_DIR:?set BENCH_DIR}"
DS="$BENCH/datasets/aider-all/aider-polyglot"
BLOCK=(--add-host host.docker.internal:host-gateway)
while read -r h; do BLOCK+=(--add-host "$h"); done < <(sed -n 's/^ *- "\([^"]*:0\.0\.0\.0\)"$/\1/p' "$BENCH/compose-host.yaml")
# Memory cap for every bench container: a runaway solution is OOM-killed alone, never the vLLM server.
CAP=(--memory 8g --memory-swap 8g)
GRADLE=(-e GRADLE_USER_HOME=/opt/gradle-home -v "$BENCH/gradle-home:/opt/gradle-home")
image_tag() {   # the kit's own stable tag for a task image (independent of Harbor's per-trial tags)
  printf 'qla-ud/%s:latest' "$(printf '%s' "$1" | tr 'A-Z' 'a-z')"
}
image_for() {   # the task image, built from the dataset's own environment/ on first use
  local tag; tag=$(image_tag "$1")
  if ! docker image inspect "$tag" >/dev/null 2>&1; then
    docker build -q -t "$tag" "$DS/$1/environment" >/dev/null 2>&1 || return 1
  fi
  printf '%s\n' "$tag"
}
