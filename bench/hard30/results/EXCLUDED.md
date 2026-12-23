# Excluded passes

These result directories were run during the bench but are not in `per_pass.csv` / `per_task.csv`
and not in any number in the README. Reasons:

| Pass dir | Status | Reason |
|---|---|---|
| `ud-20261205T122533Z` | scrapped | A looped-Qwen4 variant, which is not one of the four models compared; stopped after 55 min with 0 tasks finished. |
| `ud-20261206T210331Z` | scrapped | A Qwen4 xhigh start stopped after about 4 min (the Claude arms were run first). |
| `ud-20261207T110438Z` | partial | Qwen4 xhigh pass 3, cut at the 11:00 run deadline (exit 124): 22 of 30 tasks finished, 18 solved. Not a full pass, so Qwen4 xhigh has 2 counted passes. |
| `ud-20261204T045852Z` | not comparable | Qwen4 runs of 2026-12-03/04 before the corrected settings (context 512k, autocompact 393k, 128k output cap). |
| `ud-20261204T051023Z` | not comparable | same |
| `ud-20261204T051532Z` | not comparable | same |
| `ud-20261223T072013Z` | partial | Nano + Claude pass 2: Claude's safeguards refused a request, and the runner stops the pass when that happens. 10 of 30 tasks finished, 7 solved, $2.11. Nano + Claude therefore has 2 counted passes. |
| `ud-20261220T134400Z` | not comparable | Nano alone (high) on an older engine (Basalt 0.10.0), one pass: 27 of 30, the same three misses as the counted passes. |
| `ud-20261219T045851Z` | not comparable | Nano alone at effort max on Basalt 0.9.0, one pass: 28 of 30 in 125 min. |

Also not used: an earlier Inkling number (3.93 rounds) that was measured on an RTX 3090 with a community
W4A16 build.

One counted pass is flagged rather than excluded: Qwen4 alone (high), `ud-20261206T091832Z`, hung for about
10 h because the model wrote infinite-loop jest probe specs for javascript list-ops and the hidden-test
check had no timeout at the time. The task counts as failed (25/30), and the 705 min wall time of that
pass is left out of the medians in the README table (medians are used). Without this pass, Qwen4 alone
(high) is about 27.0 solved and 330k tokens per solved task. `bench/ud/verify.sh` now has a grading
timeout (`UD_GRADE_TIMEOUT`, default 900 s); the 32 first-round passes were graded without it, the Basalt passes with it.
