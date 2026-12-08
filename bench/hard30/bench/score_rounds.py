#!/usr/bin/env python3
"""Rounds-to-solve for 6-round runs. Per task: the first round after which every check passed
(round k+1's prompt opens "Review round", or the run ended done after round k); None = unsolved.
usage: score_rounds.py RESULTS_DIR [RESULTS_DIR ...]   (paired view when two or more are given)"""
import glob
import json
import os
import re
import sys

def first_pass(td):
    prompts = sorted(glob.glob(td + "/state/*/*/round-*.prompt.md"),
                     key=lambda p: int(re.search(r"round-(\d+)", p).group(1)))
    for p in prompts:
        k = int(re.search(r"round-(\d+)", p).group(1))
        if k > 1 and open(p, encoding="utf-8", errors="replace").read(40).startswith("Review round"):
            return k - 1
    return None

def harness_cost(td):
    """Plan and failure calls (advisor-harness.jsonl); adv_cost holds only the ask calls."""
    c = 0.0
    for f in glob.glob(td + "/state/**/advisor-harness.jsonl", recursive=True):
        for ln in open(f, encoding="utf-8", errors="replace"):
            try:
                c += float(json.loads(ln).get("cost_usd") or 0)
            except ValueError:
                pass
    return c

def load(d):
    out = {}
    for rj in glob.glob(os.path.join(d, "*/result.json")):
        td = os.path.dirname(rj); r = json.load(open(rj))
        fp = first_pass(td)
        if r.get("pass") is True and fp is None:
            fp = int(r.get("rounds") or 0) or None          # done without a review round
        if r.get("pass") is not True:
            fp = None                                      # the hidden tests are the truth
        out[r["task"]] = {"fp": fp, "tok": int(r.get("tokens") or 0), "wall": r.get("wall_s", 0),
                          "cost": float(r.get("adv_cost") or 0) + harness_cost(td)}
    return out

runs = [(os.path.basename(d.rstrip("/")), load(d)) for d in sys.argv[1:]]
for name, R in runs:
    s = [v["fp"] for v in R.values() if v["fp"]]
    print("%s  n=%d solved=%d mean_round=%.2f report_tokens=%.1fM wall=%.0fmin claude=$%.2f" % (
        name, len(R), len(s), sum(s) / len(s) if s else 0, sum(v["tok"] for v in R.values()) / 1e6,
        sum(v["wall"] for v in R.values()) / 60, sum(v["cost"] for v in R.values())))
if len(runs) >= 2:
    base, B = runs[0]
    for name, R in runs[1:]:
        both = [t for t in B if t in R and B[t]["fp"] and R[t]["fp"]]
        faster = sum(R[t]["fp"] < B[t]["fp"] for t in both); slower = sum(R[t]["fp"] > B[t]["fp"] for t in both)
        gain = sum(1 for t in B if t in R and R[t]["fp"] and not B[t]["fp"])
        loss = sum(1 for t in B if t in R and B[t]["fp"] and not R[t]["fp"])
        d = sum(R[t]["fp"] - B[t]["fp"] for t in both) / len(both) if both else 0
        print("%s vs %s: solved +%d/-%d; on %d both solved: faster %d slower %d, mean round diff %+.2f" % (
            name, base, gain, loss, len(both), faster, slower, d))
