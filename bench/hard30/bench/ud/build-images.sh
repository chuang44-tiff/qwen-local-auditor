#!/usr/bin/env bash
# Build every task image the comparison needs, up front (4 at a time).
set -u
. "${BENCH_DIR:?set BENCH_DIR}/ud/lib.sh"
export -f image_for image_tag; export DS
export BENCH_DIR
xargs -P 4 -I{} bash -c '. "$BENCH_DIR/ud/lib.sh"; t={}; if image_for "$t" >/dev/null; then echo "ok $t"; else echo "FAILED $t"; fi' < "${1:-${BENCH_DIR:?set BENCH_DIR}/tasks-aider.txt}"
