#!/usr/bin/env bash
# UD_TASKS through run-task-r6.sh (up to 6 rounds), UD_CONC at a time.
set -u
OUT="${BENCH_DIR:?set BENCH_DIR}/results/ud-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$OUT"
python3 "${BENCH_DIR:?set BENCH_DIR}/watch-metrics.py" --url "${QWEN_BASE_URL:-http://localhost:8001}/metrics" --csv "$OUT.metrics.csv" --until "$OUT/.done" > "$OUT.watch.log" 2>&1 &
xargs -P "${UD_CONC:-4}" -I{} "${BENCH_DIR:?set BENCH_DIR}/ud/run-task-r6.sh" {} "$OUT" < "${UD_TASKS:-${BENCH_DIR:?set BENCH_DIR}/tasks-aider.txt}"
touch "$OUT/.done"; wait
echo "$OUT"
