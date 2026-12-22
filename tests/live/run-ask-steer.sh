#!/usr/bin/env bash
# Live test of the side answer (--ask) and steer now (--send --now). Needs a QUIET
# server (nothing running/waiting). Run by hand; CI never runs this.
# Usage: run-ask-steer.sh [OUTDIR]   (logs land there; a temp folder by default)
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)" || exit 1
QA="${QWEN_AGENT:-$ROOT/skill/local-auditor/qwen-agent.sh}"

# The same machine config qwen-agent reads (CRs stripped), so we probe the right server.
_cfg="${QWEN_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/qwen-agent/config}"
if [ -f "$_cfg" ] && [ -r "$_cfg" ]; then
  eval "$(tr -d '\r' < "$_cfg")"
fi
unset _cfg
BASE="${QWEN_BASE_URL:-http://127.0.0.1:8000}"

PY=""
for _p in "${QWEN_PYTHON:-}" python3 python; do
  [ -n "$_p" ] && "$_p" -c 'import json' >/dev/null 2>&1 && { PY="$_p"; break; }
done
[ -n "$PY" ] || { echo "no working python (set QWEN_PYTHON)"; exit 1; }

m="$(curl -s -m5 "$BASE/metrics")" || { echo "metrics unreachable: $BASE/metrics"; exit 1; }
# Requests running plus waiting: vLLM's text metrics, or basalt's JSON ones. A server
# whose load cannot be read is refused, never taken for a quiet one.
busy="$(printf '%s\n' "$m" | "$PY" -c '
import json, re, sys
text = sys.stdin.read()
try:
    slots = json.loads(text)["live"]["slots"]
    print(int(slots["active"]) + int(slots["queue_depth"]))
except (ValueError, KeyError, TypeError):
    total = 0
    for key in ("running", "waiting"):
        found = re.findall(r"(?m)^vllm:num_requests_%s(?:\{[^}]*\})? +(\S+)" % key, text)
        if not found:
            sys.exit("no request counts for %s" % key)
        total += sum(float(v) for v in found)
    print(int(total))
')" || { echo "REFUSING: cannot read the server load from $BASE/metrics"; exit 1; }
busy="${busy%$'\r'}"
[ "$busy" = 0 ] || { echo "REFUSING: server not quiet ($busy in flight)"; exit 1; }

OUT="${1:-}"
[ -n "$OUT" ] || OUT="$(mktemp -d "${TMPDIR:-/tmp}/ask-steer.XXXXXXXX")" || exit 1
mkdir -p "$OUT/work" || exit 1
OUT="$(cd "$OUT" && pwd)" || exit 1
# Git Bash: a path both the shell and a native python read the same way.
command -v cygpath >/dev/null 2>&1 && OUT="$(cygpath -m "$OUT")"
# The runs' registry and inboxes live under OUT, and no page viewer is started: there
# is nothing of anybody else's to disturb and nothing to stop afterwards.
export XDG_CACHE_HOME="$OUT/cache" QWEN_WATCH=1 QWEN_WATCH_NOSERVE=1 QWEN_STREAM=1
export QWEN_SIDE_ASK=1
WATCH="$OUT/cache/qwen-agent/watch"

AGENT=""     # pid of the agent run that is still to be waited for
ID=""        # its run id

# $1 and everything it started.
kill_tree() {
  if [ -r "/proc/$1/winpid" ]; then        # Git Bash: taskkill follows native children
    MSYS2_ARG_CONV_EXCL='*' taskkill /F /T /PID "$(cat "/proc/$1/winpid")" >/dev/null 2>&1
  else
    for _c in $(ps -A -o pid= -o ppid= | awk -v p="$1" '$2 == p {print $1}'); do
      kill_tree "$_c"
    done
  fi
  kill -TERM "$1" 2>/dev/null
}

cleanup() {
  [ -n "$AGENT" ] && kill -0 "$AGENT" 2>/dev/null && kill_tree "$AGENT"
  AGENT=""
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# "<Bash calls started> <Bash calls finished>" of the run, from its activity file
# (lib/watch.py activity_path); "missing" while there is no such file.
bash_calls() {
  "$PY" - "$WATCH/$ID.activity.jsonl" <<'PY' | tr -d '\r'
import json
import sys
n = {"pre": 0, "post": 0}
try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("tool") == "Bash" and rec.get("ev") in n:
                n[rec["ev"]] += 1
except FileNotFoundError:
    print("missing")
else:
    print(n["pre"], n["post"])
PY
}

# The pids of the processes that run the agent's own command. Its duration names this
# script run, so nobody else's sleep is ever counted.
sleepers() {
  if [ -r /proc/self/cmdline ]; then         # Linux, Git Bash
    for _f in /proc/[0-9]*/cmdline; do
      case "$(tr '\0' ' ' 2>/dev/null < "$_f")" in
        sleep\ "$SECS "|*/sleep\ "$SECS "|*/sleep.exe\ "$SECS ")
          _f="${_f%/cmdline}"; echo "${_f#/proc/}" ;;
      esac
    done 2>/dev/null
  else
    ps -A -o pid= -o args= | awk -v s="$SECS" 'NF == 3 && $2 ~ /(^|\/)sleep$/ && $3 == s {print $1}'
  fi
}

# Start one agent that sits in a sleep, and wait until it does. $1 names its logs, $2 is
# how long it sleeps, $3 what else its prompt says. On failure WHY says what was missing.
start_agent() {
  SECS="$2.$$"
  ( cd "$OUT/work" && exec bash "$QA" --shallow --toolset Bash -t 'Bash(sleep:*)' --timeout 600 \
      "Run exactly this one command with the Bash tool, in the foreground, with the tool's timeout set to 300000 milliseconds: sleep $SECS
$3When it has finished, reply with only the word DONE." ) > "$OUT/$1.out" 2> "$OUT/$1.err" < /dev/null &
  AGENT=$!
  ID=""
  _calls=""
  _end=$((SECONDS + 180))
  while [ "$SECONDS" -lt "$_end" ]; do
    ID="$(sed -n 's/^watch: .*#\([0-9a-f]\{12\}\).*/\1/p' "$OUT/$1.err" 2>/dev/null | head -n 1)"
    [ -n "$ID" ] && _calls="$(bash_calls)"
    [ "$_calls" = "1 0" ] && return 0
    kill -0 "$AGENT" 2>/dev/null || break
    sleep 1
  done
  if [ -z "$ID" ]; then
    WHY="no 'watch:' line with a run id"
  elif [ "$_calls" = missing ]; then
    WHY="no activity file $WATCH/$ID.activity.jsonl"
  else
    WHY="the agent never sat in one Bash call (started, finished: $_calls)"
  fi
  return 1
}

# Queue one ordinary note ($2) for the running agent; its id, or nothing. $1 names the log.
send_note() {
  bash "$QA" --send "$ID" "$2" 2>> "$OUT/$1.send" | head -n 1 | tr -d '\r'
}

# What --notes says became of note $2, from the listing kept in $OUT/$1.notes.
note_state() {
  bash "$QA" --notes "$ID" 2>&1 | tr -d '\r' > "$OUT/$1.notes"
  sed -n "s/^[0-9:]*  \(.*\)  $2  .*/\1/p" "$OUT/$1.notes"
}

# Wait up to $1 seconds for the run to end by itself; its exit code is left in RC.
wait_agent() {
  _end=$((SECONDS + $1))
  while kill -0 "$AGENT" 2>/dev/null; do
    [ "$SECONDS" -lt "$_end" ] || return 1
    sleep 1
  done
  wait "$AGENT"
  RC=$?
  AGENT=""
}

res=0
fail() {   # check, reason
  echo "FAIL $1 ($2); logs: $OUT/$1.* and $WATCH/$ID.*"
  res=1
}

if start_agent steer 120 ""; then
  t0=$SECONDS
  bash "$QA" --ask --wait 30 "$ID" "Which command are you running right now?" \
    > "$OUT/ask.out" 2> "$OUT/ask.err"
  c=$?
  took=$((SECONDS - t0))
  # its lines without `asked <id>` / `answer from ...` and the side line
  answer="$(tr -d '\r' < "$OUT/ask.out" | sed -e '/^asked /d' -e '/^answer from /d' -e '/^.side answer; /d')"
  if [ "$c" -ne 0 ]; then
    fail ask "--ask exit $c after ${took}s"
  elif [ "$took" -ge 30 ]; then
    fail ask "the answer took ${took}s"
  elif ! tr -d '\r' < "$OUT/ask.out" | grep -qx '(side answer; the agent did not see this)'; then
    fail ask "the answer did not come from a side copy"
  elif ! printf '%s\n' "$answer" | grep -qi sleep; then
    fail ask "the answer does not name the sleep command: $answer"
  elif [ "$(bash_calls)" != "1 0" ] || ! kill -0 "$AGENT" 2>/dev/null; then
    fail ask "the agent is no longer in the same tool call (started, finished: $(bash_calls))"
  else
    echo "PASS ask  (${took}s)"
  fi

  before="$(sleepers)"
  t0=$SECONDS
  bash "$QA" --send --now "$ID" "Stop waiting. Reply with only the word STEERED." \
    > "$OUT/steer.send" 2>&1
  c=$?
  if [ "$c" -ne 0 ]; then
    fail steer "--send --now exit $c"
  elif ! wait_agent 60; then
    fail steer "the run had not ended 60s after the steer"
  elif [ "$RC" -ne 0 ]; then
    fail steer "the run exited $RC"
  elif ! grep -q STEERED "$OUT/steer.out"; then
    fail steer "the answer is not STEERED"
  elif [ -z "$before" ]; then
    fail steer "its sleep $SECS was not found while it ran, so its end cannot be checked"
  elif left="$(sleepers)"; [ -n "$left" ]; then
    fail steer "its sleep $SECS still runs (pids: $(printf '%s' "$left" | tr '\n' ' '))"
  else
    echo "PASS steer  ($((SECONDS - t0))s)"
  fi
else
  fail ask "not run: $WHY"
  fail steer "$WHY"
fi
cleanup

# Ordinary notes the agent has not read yet, then a steer. After the stop claude reads the
# note first, and this agent would go back to its sleep: the steer must not wait for that.
if start_agent note-then-steer 120 "Whenever an ordinary note arrives, acknowledge it only by running the same command again. An urgent note goes before all of this.
"; then
  nid="$(send_note note-then-steer "The build machine is called NOTED.")"
  sleep 5                                   # let the driver hand the note to claude first
  t0=$SECONDS
  bash "$QA" --send --now --wait 15 "$ID" "Stop waiting. Reply with only the word STEERED." \
    >> "$OUT/note-then-steer.send" 2>&1
  c=$?
  took=$((SECONDS - t0))
  if [ -z "$nid" ]; then
    fail note-then-steer "the note was not queued"
  elif [ "$c" -ne 0 ]; then
    fail note-then-steer "the steer was not delivered in 15s (--send --now --wait exit $c)"
  elif ! wait_agent 60; then
    fail note-then-steer "the run had not ended 60s after the steer"
  elif [ "$RC" -ne 0 ]; then
    fail note-then-steer "the run exited $RC"
  elif ! grep -q STEERED "$OUT/note-then-steer.out"; then
    fail note-then-steer "the answer is not STEERED"
  else
    state="$(note_state note-then-steer "$nid")"
    if [ "$state" = delivered ]; then
      echo "PASS note-then-steer  (delivered in ${took}s)"
    else
      fail note-then-steer "the note ended as '${state:-not listed}'"
    fi
  fi
else
  fail note-then-steer "$WHY"
fi
cleanup

# Two ordinary notes and no steer: both are read when the call returns, and the run ends.
if start_agent two-notes 45 "A note that arrives needs no action.
"; then
  one="$(send_note two-notes "The first fact: the sky is blue.")"
  two="$(send_note two-notes "The second fact: grass is green.")"
  _end=$((SECONDS + 90))
  while [ "$SECONDS" -lt "$_end" ] && [ "$(bash_calls)" = "1 0" ] && kill -0 "$AGENT" 2>/dev/null; do
    sleep 1
  done
  t0=$SECONDS
  if [ -z "$one" ] || [ -z "$two" ]; then
    fail two-notes "a note was not queued"
  elif [ "$(bash_calls)" = "1 0" ]; then
    fail two-notes "the sleep never ended"
  elif ! wait_agent 60; then
    fail two-notes "the run had not ended 60s after its call"
  elif [ "$RC" -ne 0 ]; then
    fail two-notes "the run exited $RC"
  else
    state="$(note_state two-notes "$one"), $(note_state two-notes "$two")"
    if [ "$state" = "delivered, delivered" ]; then
      echo "PASS two-notes  (ended $((SECONDS - t0))s after the call)"
    else
      fail two-notes "the notes ended as '$state'"
    fi
  fi
else
  fail two-notes "$WHY"
fi
exit "$res"
