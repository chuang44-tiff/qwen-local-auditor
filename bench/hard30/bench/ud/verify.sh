#!/usr/bin/env bash
# The checklist check: run the task's hidden tests (patched to run ALL cases) against the repo
# in a FRESH container, print the test output, exit 0 only when the grader's reward is 1.
set -u
. "${BENCH_DIR:?set BENCH_DIR}/ud/lib.sh"
T=${1:?task}; REPO=$(pwd); IMG=$(image_for "$T")
LOGS=$(mktemp -d "${BENCH_DIR:?set BENCH_DIR}/ud/tmp/logs.XXXXXX")
GN="grade-$$-$RANDOM"   # a hung grader (e.g. infinite-loop jest specs) must not stall the run
timeout -k 15 "${UD_GRADE_TIMEOUT:-900}" docker run --rm --name "$GN" "${CAP[@]}" "${BLOCK[@]}" "${GRADLE[@]}" -v "$REPO:/src:ro" -v "$DS/$T/tests:/tests:ro" -v "$LOGS:/logs/verifier" \
  "$IMG" bash -c 'shopt -s dotglob; cp -a /src/* /app/ 2>/dev/null; rm -rf /app/.git; cd /app && bash /tests/test.sh' 2>&1 | tail -c 20000
docker rm -f "$GN" >/dev/null 2>&1   # timeout kills the client, not the container
r=$(cat "$LOGS/reward.txt" 2>/dev/null || echo 0)
docker run --rm -v "$LOGS:/l" alpine sh -c 'rm -rf /l/*' >/dev/null 2>&1; rmdir "$LOGS" 2>/dev/null
echo "REWARD $r"
[ "$r" = 1 ]
