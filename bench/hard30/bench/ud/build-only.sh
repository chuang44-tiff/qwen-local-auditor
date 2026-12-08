#!/usr/bin/env bash
# QWEN_TEST_CMD for the coder: compile/syntax-check the solution in the task's own toolchain,
# without the hidden tests (the coder's equivalent of the compiler it had under Harbor).
# Runs in qwen-test's worktree; selectors are ignored.
set -u
. "${BENCH_DIR:?set BENCH_DIR}/ud/lib.sh"
lang=${QLA_UD_TASK#polyglot_}; lang=${lang%%_*}
case "$lang" in
  python) c='for f in $(ls *.py | grep -v _test); do python3 -m py_compile "$f" || exit 1; done; echo BUILD OK' ;;
  go) c='go build ./... && go vet ./... && echo BUILD OK' ;;
  rust) c='cargo build -q && echo BUILD OK' ;;
  java) c='./gradlew compileJava --no-daemon -q --console=plain && echo BUILD OK' ;;
  cpp) c='for f in *.cpp; do [ -f "$f" ] && g++ -std=c++17 -fsyntax-only -I. "$f" || exit 1; done; echo BUILD OK' ;;
  javascript) c='for f in $(ls *.js | grep -vE "spec|test|config"); do node --check "$f" || exit 1; done; echo BUILD OK' ;;
  *) echo "unknown language $lang"; exit 2 ;;
esac
# Build output is written as root inside the container: hand it back to the host user so the
# worktree stays removable.
exec docker exec -w "$PWD" "${QLA_UD_CPREFIX:-ud-}$QLA_UD_TASK" bash -lc "$c; rc=\$?; chown -R $(id -u):$(id -g) . 2>/dev/null; exit \$rc"
