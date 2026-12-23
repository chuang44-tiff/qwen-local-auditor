"""Rounds to pass on a matched task set, from per_task.csv.

For each model, keep only the tasks solved in every pass of both the alone arm and the
Claude arm, then compare the mean first-passing round. This removes the selection effect of
"mean rounds over solved tasks", where an arm that solves more (harder) tasks is averaged over
a different set.

Run: python3 matched_rounds.py [per_task.csv]
"""
import csv
import sys
from collections import defaultdict

PAIRS = [
    ("Flash-Next alone (xhigh)", "Flash-Next + Claude (xhigh)"),
    ("Qwen4 alone (high)", "Qwen4 + Claude (high)"),
    ("Inkling alone (high)", "Inkling + Claude (high)"),
    ("27B alone (xhigh)", "27B + Claude (xhigh)"),
    ("Muse alone (xhigh, Basalt)", "Muse + Claude (xhigh, Basalt)"),
    ("Muse alone (xhigh, Basalt)", "Muse + Opus 5.5 (xhigh, Basalt)"),
    ("Muse + Claude (xhigh, Basalt)", "Muse + Opus 5.5 (xhigh, Basalt)"),
    ("Nano alone (high, Basalt)", "Nano + Claude (high, Basalt)"),
    ("Flash-Next alone (xhigh, Basalt)", "Flash-Next + Opus 5.6 (xhigh, Basalt)"),
    ("Flash-Next alone (xhigh, Basalt)", "Flash-Next + Opus 5.5 (xhigh, Basalt)"),
    ("Flash-Next + Opus 5.6 (xhigh, Basalt)", "Flash-Next + Opus 5.5 (xhigh, Basalt)"),
]


def main(path):
    runs = defaultdict(list)          # (arm, task) -> [first_pass_round or None, ...]
    for r in csv.DictReader(open(path, newline="")):
        runs[(r["arm"], r["task"])].append(int(r["first_pass_round"]) if r["solved"] == "True" else None)
    print("model       tasks  alone  claude  change")
    for alone, claude in PAIRS:
        tasks = sorted(t for (arm, t) in runs if arm == alone)
        keep = [t for t in tasks
                if None not in runs[(alone, t)] and None not in runs[(claude, t)]]
        a = [x for t in keep for x in runs[(alone, t)]]
        c = [x for t in keep for x in runs[(claude, t)]]
        ma, mc = sum(a) / len(a), sum(c) / len(c)
        print("%-11s %5d  %5.2f  %6.2f  %+6.2f" % (alone.split(" ")[0], len(keep), ma, mc, mc - ma))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "per_task.csv")
