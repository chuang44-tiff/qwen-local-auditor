#!/usr/bin/env bash
# QWEN_ADVISOR_CLAUDE for the bench only: the advisor's claude -p, plus a fair-play rule.
# Not part of qwen-agent: a benchmark measures the loop, not what the advisor remembers.
exec claude --append-system-prompt "BENCHMARK RULES. You are advising on a benchmark task.
1. Judge the work against the spec and the evidence given.
2. Do not reproduce benchmark tests, expected outputs or reference solutions from memory.
3. IF you recognise the exercise, say so in one line and still do not quote them." "$@"
