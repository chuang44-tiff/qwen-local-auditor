#!/usr/bin/env python3
"""Export the per-pass numbers of the hard-30 bench to CSV and JSON (numbers only).

Reads the raw result directories read-only and writes only numeric/score fields: no transcripts,
prompts, plans, advisor text or workspace content.

usage: make_results.py RESULTS_ROOT ARMS_ROOT [OUT_DIR [TRANSCRIPTS_ROOT]]
  RESULTS_ROOT  directory holding the ud-<UTC> pass directories (BENCH_DIR/results)
  ARMS_ROOT     directory holding the per-run folders with arms.txt (the "took=" pass wall times);
                optional: wall minutes are left empty when no arms.txt names a pass
                passes missing there are timed from the start/done lines of RESULTS_ROOT/*.log
  OUT_DIR       default: the directory of this script
  TRANSCRIPTS_ROOT  the client's session transcripts (~/.claude/projects); fills the output-token
                columns, which stay empty without it. Only the usage counts are read.

The first-passing-round logic (first_pass, harness_cost, load) is copied from bench/score_rounds.py
so the numbers are the same as `python3 bench/score_rounds.py <pass dir>`.
"""
import collections
import csv
import datetime
import glob
import json
import os
import re
import sys

# (arm label, pass dir): the 32 counted passes of the first round (vLLM), then the passes on Basalt
PASSES = [
    ('Flash-Next alone (xhigh)', 'ud-20261205T132815Z'),
    ('Flash-Next alone (xhigh)', 'ud-20261205T144926Z'),
    ('Flash-Next alone (xhigh)', 'ud-20261205T161131Z'),
    ('Flash-Next + Claude (xhigh)', 'ud-20261207T154014Z'),
    ('Flash-Next + Claude (xhigh)', 'ud-20261207T164758Z'),
    ('Flash-Next + Claude (xhigh)', 'ud-20261207T175033Z'),
    ('Qwen4 alone (high)', 'ud-20261204T215248Z'),
    ('Qwen4 alone (high)', 'ud-20261205T034510Z'),
    ('Qwen4 alone (high)', 'ud-20261206T091832Z'),
    ('Qwen4 + Claude (high)', 'ud-20261207T005814Z'),
    ('Qwen4 + Claude (high)', 'ud-20261207T024212Z'),
    ('Qwen4 + Claude (high)', 'ud-20261207T190021Z'),
    ('Qwen4 alone (xhigh)', 'ud-20261204T172440Z'),
    ('Qwen4 alone (xhigh)', 'ud-20261207T045433Z'),
    ('Inkling alone (high)', 'ud-20261205T110554Z'),
    ('Inkling alone (high)', 'ud-20261205T175326Z'),
    ('Inkling alone (high)', 'ud-20261205T211732Z'),
    ('Inkling alone (xhigh)', 'ud-20261205T084812Z'),
    ('Inkling alone (xhigh)', 'ud-20261205T195016Z'),
    ('Inkling alone (xhigh)', 'ud-20261205T223532Z'),
    ('Inkling + Claude (high)', 'ud-20261206T212030Z'),
    ('Inkling + Claude (high)', 'ud-20261206T224336Z'),
    ('Inkling + Claude (high)', 'ud-20261206T234125Z'),
    ('27B alone (xhigh)', 'ud-20261205T014632Z'),
    ('27B alone (xhigh)', 'ud-20261206T012215Z'),
    ('27B alone (xhigh)', 'ud-20261206T030052Z'),
    ('27B alone (medium)', 'ud-20261206T044225Z'),
    ('27B alone (medium)', 'ud-20261206T060556Z'),
    ('27B alone (medium)', 'ud-20261206T074418Z'),
    ('27B + Claude (xhigh)', 'ud-20261207T215753Z'),
    ('27B + Claude (xhigh)', 'ud-20261207T234515Z'),
    ('27B + Claude (xhigh)', 'ud-20261208T012212Z'),
    ('Flash-Next alone (xhigh, Basalt)', 'ud-20261218T142526Z'),
    ('Muse alone (xhigh, Basalt)', 'ud-20261222T234738Z'),
    ('Muse alone (xhigh, Basalt)', 'ud-20261223T004730Z'),
    ('Muse alone (xhigh, Basalt)', 'ud-20261223T011746Z'),
    ('Muse + Claude (xhigh, Basalt)', 'ud-20261223T015127Z'),
    ('Muse + Claude (xhigh, Basalt)', 'ud-20261223T023009Z'),
    ('Muse + Claude (xhigh, Basalt)', 'ud-20261223T030108Z'),
    ('Muse + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T202837Z'),
    ('Muse + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T212105Z'),
    ('Muse + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T221543Z'),
    ('Nano alone (high, Basalt)', 'ud-20261223T044013Z'),
    ('Nano alone (high, Basalt)', 'ud-20261223T062155Z'),
    ('Nano alone (high, Basalt)', 'ud-20261223T073313Z'),
    ('Nano + Claude (high, Basalt)', 'ud-20261223T053545Z'),
    ('Nano + Claude (high, Basalt)', 'ud-20261223T083205Z'),
    ('Flash-Next + Opus 5.6 (xhigh, Basalt)', 'ud-20261223T132607Z'),
    ('Flash-Next + Opus 5.6 (xhigh, Basalt)', 'ud-20261223T142536Z'),
    ('Flash-Next + Opus 5.6 (xhigh, Basalt)', 'ud-20261223T152612Z'),
    ('Flash-Next + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T165648Z'),
    ('Flash-Next + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T175554Z'),
    ('Flash-Next + Opus 5.5 (xhigh, Basalt)', 'ud-20261223T191128Z'),
]

EXCLUDED = ["ud-20261205T122533Z", "ud-20261206T210331Z", "ud-20261207T110438Z",
            "ud-20261204T045852Z", "ud-20261204T051023Z", "ud-20261204T051532Z"]


# ---- copied from bench/score_rounds.py ----
def first_pass(td):
    prompts = sorted(glob.glob(td + "/state/*/*/round-*.prompt.md"),
                     key=lambda p: int(re.search(r"round-(\d+)", p).group(1)))
    for p in prompts:
        k = int(re.search(r"round-(\d+)", p).group(1))
        if k > 1 and open(p, encoding="utf-8", errors="replace").read(40).startswith("Review round"):
            return k - 1
    return None


def harness_cost(td):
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
            fp = int(r.get("rounds") or 0) or None
        if r.get("pass") is not True:
            fp = None
        out[r["task"]] = {"fp": fp, "tok": int(r.get("tokens") or 0), "wall": r.get("wall_s", 0),
                          "cost": float(r.get("adv_cost") or 0) + harness_cost(td)}
    return out
# ---- end of copied code ----


def line_count(d, name):
    n = 0
    for f in glob.glob(d + "/*/state/**/" + name, recursive=True):
        n += sum(1 for _ in open(f, encoding="utf-8", errors="replace"))
    return n


def log_minutes(res_root, pass_dir):
    for f in glob.glob(os.path.join(res_root, "*.log")):
        start = None
        for ln in open(f, encoding="utf-8", errors="replace"):
            stamp = re.search(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d)\s*$", ln)
            if not ln.startswith("== ") or not stamp:
                continue
            t = datetime.datetime.fromisoformat(stamp.group(1))
            if " start " in ln:
                start = t
            elif " done " in ln and "/" + pass_dir + " " in ln and start:
                return (t - start).total_seconds() / 60.0
    return None


def transcript_index(root):
    main, sub = {}, collections.defaultdict(list)
    for dp, _, files in os.walk(root):
        for f in files:
            if f.endswith(".jsonl"):
                p = os.path.join(dp, f)
                if os.path.basename(dp) == "subagents":
                    sub[os.path.basename(os.path.dirname(dp))].append(p)
                else:
                    main[f[:-6]] = p
    return main, sub


def out_tokens(path):
    """Output tokens of one transcript: the largest count seen per message id, summed."""
    best = {}
    for ln in open(path, encoding="utf-8", errors="replace"):
        try:
            m = json.loads(ln).get("message")
        except (ValueError, AttributeError):
            continue
        if isinstance(m, dict) and m.get("id") and m.get("usage"):
            best[m["id"]] = max(best.get(m["id"], 0), m["usage"].get("output_tokens") or 0)
    return sum(best.values())


def pass_output(d, index):
    main, sub = index
    ids = {json.load(open(f)).get("session") for f in glob.glob(d + "/*/state/*/*/round-*.json")}
    own = sum(out_tokens(main[s]) for s in ids if s in main)
    return own, sum(out_tokens(p) for s in ids if s for p in sub.get(s, []))


def took_minutes(arms_root, pass_dir):
    for f in glob.glob(os.path.join(arms_root, "*", "arms.txt")):
        for ln in open(f, encoding="utf-8", errors="replace"):
            if "results/" + pass_dir + " " in ln:
                m = re.search(r"took=(\d+)s", ln)
                if m:
                    return int(m.group(1)) / 60.0
    return None


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    res_root, arms_root = sys.argv[1], sys.argv[2]
    out_dir = sys.argv[3] if len(sys.argv) > 3 else os.path.dirname(os.path.abspath(__file__))
    index = transcript_index(sys.argv[4]) if len(sys.argv) > 4 else None
    tasks, passes = [], []
    for arm, pd in PASSES:
        R = load(os.path.join(res_root, pd))
        for t in sorted(R):
            v = R[t]
            tasks.append({"arm": arm, "pass_dir": pd, "task": t, "solved": bool(v["fp"]),
                          "first_pass_round": v["fp"] if v["fp"] else "", "local_tokens": v["tok"],
                          "wall_s": v["wall"], "claude_usd": round(v["cost"], 4)})
        solved = [v["fp"] for v in R.values() if v["fp"]]
        n = len(R)
        tok = sum(v["tok"] for v in R.values())
        wall = took_minutes(arms_root, pd)
        if wall is None:
            wall = log_minutes(res_root, pd)
        own, sub = pass_output(os.path.join(res_root, pd), index) if index else (None, None)
        passes.append({
            "arm": arm, "pass_dir": pd, "tasks": n, "solved": len(solved),
            "mean_rounds_solved": round(sum(solved) / len(solved), 2) if solved else "",
            "mean_rounds_miss_as_7": round((sum(solved) + 7 * (n - len(solved))) / n, 2),
            "local_tokens_m": round(tok / 1e6, 1),
            "tokens_per_solved_k": round(tok / len(solved) / 1000) if solved else "",
            "pass_wall_min": round(wall) if wall is not None else "",
            "min_per_solved": round(wall / len(solved), 1) if wall is not None and solved else "",
            "claude_usd": round(sum(v["cost"] for v in R.values()), 2),
            "ask_calls": line_count(os.path.join(res_root, pd), "advisor-calls.jsonl"),
            "plan_harness_calls": line_count(os.path.join(res_root, pd), "advisor-harness.jsonl"),
            "output_tokens_m": round((own + sub) / 1e6, 2) if index else "",
            "subagent_output_tokens_m": round(sub / 1e6, 2) if index else "",
            "output_per_solved_k": round((own + sub) / len(solved) / 1000, 1) if index and solved else "",
        })
    for name, rows in (("per_task", tasks), ("per_pass", passes)):
        with open(os.path.join(out_dir, name + ".csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
        with open(os.path.join(out_dir, name + ".json"), "w") as f:
            json.dump(rows, f, indent=1); f.write("\n")
    print("wrote %d task rows, %d pass rows to %s" % (len(tasks), len(passes), out_dir))


if __name__ == "__main__":
    main()
