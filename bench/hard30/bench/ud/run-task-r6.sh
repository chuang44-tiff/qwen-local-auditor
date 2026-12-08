#!/usr/bin/env bash
# One task through "${QA_BIN:-qwen-agent}" --until-done, up to UD_ROUNDS (6) rounds and UD_BUDGET (5400) s.
# Each round after the first sees the hidden tests' failure output. Writes OUT/T/result.json.
set -u
. "${BENCH_DIR:?set BENCH_DIR}/ud/lib.sh"
T=$1; OUT=$2; D="$OUT/$T"; mkdir -p "$D"
IMG=$(image_for "$T"); [ -n "$IMG" ] || { echo "{\"task\":\"$T\",\"error\":\"no image\"}" > "$D/result.json"; exit 1; }
rm -rf "$D/repo"; mkdir -p "$D/repo"
( shopt -s dotglob; cp -a "$DS/$T/environment/workspace/"* "$D/repo/" ); rm -rf "$D/repo/.oracle"
git -C "$D/repo" init -q && git -C "$D/repo" -c user.name=bench -c user.email=bench@example.com add -A \
  && git -C "$D/repo" -c user.name=bench -c user.email=bench@example.com commit -qm stub
{ printf '# Goal\n\nSolve the exercise below by editing the files in this repository. Hidden tests are run by the harness after each round; `qwen-test` only compiles/syntax-checks your solution.\n\nBENCHMARK RULES.\n1. Solve the task from the spec and your own work.\n2. Do not fetch, search for or rebuild the hidden tests, expected outputs or a reference solution.\n3. Do not ask the advisor for them.\n%b\n# Spec\n\n' "${UD_EXTRA_RULE:+$UD_EXTRA_RULE\n}"
  cat "$DS/$T/instruction.md"
  printf '\n\n# Checklist\n\n- [ ] the exercise hidden tests pass -- check: cmd %s %s\n' "$BENCH/ud/verify.sh" "$T"; } > "$D/task.md"
docker rm -f "${UD_CPREFIX:-ud-}$T" >/dev/null 2>&1
docker run -d --name "${UD_CPREFIX:-ud-}$T" "${CAP[@]}" "${BLOCK[@]}" "${GRADLE[@]}" -v "$HOME:$HOME" "$IMG" sleep infinity >/dev/null
t0=$(date +%s)
( cd "$D/repo" && QLA_UD_TASK=$T QLA_UD_CPREFIX="${UD_CPREFIX:-ud-}" QWEN_TEST_CMD="$BENCH/ud/build-only.sh" QWEN_AGENT_STATE="$D/state" \
    "${QA_BIN:-qwen-agent}" --until-done "$D/task.md" -C "$D/repo" --max-rounds "${UD_ROUNDS:-6}" --budget-seconds "${UD_BUDGET:-5400}" --no-deviation-audit ${UD_ADVISOR:+--advisor "$UD_ADVISOR"} ${UD_TRIGGERS:+--advisor-triggers "$UD_TRIGGERS"} ${UD_PLAN:+--plan "$UD_PLAN"} ) \
    > "$D/until-done.log" 2>&1
rc=$?; t1=$(date +%s)
( cd "$D/repo" && "$BENCH/ud/verify.sh" "$T" ) > "$D/final-verify.log" 2>&1; pass=$?
docker rm -f "${UD_CPREFIX:-ud-}$T" >/dev/null 2>&1
rep=$(ls "$D"/state/*/*/report.md "$D"/state/*/report.md 2>/dev/null | head -1)
rounds=$(sed -n 's/^rounds: //p' "$rep" 2>/dev/null); tokens=$(sed -n 's/^tokens: //p' "$rep" 2>/dev/null)
adv_calls=$(sed -n '/^## Advisor/,/^## /s/^calls: //p' "$rep" 2>/dev/null); adv_cost=$(sed -n '/^## Advisor/,/^## /s/^cost_usd: //p' "$rep" 2>/dev/null)
printf '{"task":"%s","rc":%d,"pass":%s,"rounds":"%s","tokens":"%s","wall_s":%d,"adv_calls":"%s","adv_cost":"%s"}\n' \
  "$T" "$rc" "$([ $pass -eq 0 ] && echo true || echo false)" "$rounds" "$tokens" $((t1-t0)) "${adv_calls:-}" "${adv_cost:-}" > "$D/result.json"
cat "$D/result.json"
