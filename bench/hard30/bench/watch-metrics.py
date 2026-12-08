#!/usr/bin/env python3
"""Poll vLLM /metrics, log a CSV, and enforce the benchmark stop rules.

Exits 3 and prints "STOP: <reason>" when a rule trips:
  - any increase in preemptions
  - KV cache usage > 90% for 2 minutes
  - more than 4 requests waiting for 1 minute
Exits 0 when the file named by --until exists (the run finished).
Stdlib only; read-only against the server.
"""
import argparse
import os
import re
import sys
import time
import urllib.request

LINE = re.compile(r'^(vllm:[a-z_]+)(\{[^}]*\})?\s+([0-9.eE+-]+|NaN)$')
FIELDS = ["kv_cache_usage_perc", "num_preemptions_total", "num_requests_running",
          "num_requests_waiting", "prefix_cache_hits_total", "prefix_cache_queries_total",
          "time_to_first_token_seconds_sum", "time_to_first_token_seconds_count",
          "inter_token_latency_seconds_sum", "inter_token_latency_seconds_count",
          "prompt_tokens_total", "generation_tokens_total"]


def scrape(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        text = r.read().decode("utf-8", "replace")
    out = {}
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        name, labels, val = m.group(1)[5:], m.group(2) or "", m.group(3)
        if "reason=" in labels:          # skip per-reason breakdowns
            continue
        if name in FIELDS:
            out[name] = out.get(name, 0.0) + float(val)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8001/metrics")
    ap.add_argument("--csv", required=True)
    ap.add_argument("--interval", type=float, default=5)
    ap.add_argument("--until", help="exit 0 once this file exists")
    ap.add_argument("--kv-limit", type=float, default=0.90)
    ap.add_argument("--kv-secs", type=float, default=120)
    ap.add_argument("--wait-limit", type=float, default=4)
    ap.add_argument("--wait-secs", type=float, default=60)
    o = ap.parse_args()
    new = not os.path.exists(o.csv)
    fh = open(o.csv, "a", buffering=1)
    if new:
        fh.write("ts," + ",".join(FIELDS) + "\n")
    base_pre, kv_since, wait_since, fails = None, None, None, 0
    while True:
        if o.until and os.path.exists(o.until):
            return 0
        now = time.time()
        try:
            m = scrape(o.url)
            fails = 0
        except Exception as exc:          # a scrape failure is reported, not a stop
            fails += 1
            print("WARN: scrape failed (%d): %s" % (fails, exc), flush=True)
            if fails >= 12:
                print("STOP: metrics unreachable for 1 minute", flush=True)
                return 3
            time.sleep(o.interval)
            continue
        fh.write("%d," % now + ",".join("%g" % m.get(f, float("nan")) for f in FIELDS) + "\n")
        pre = m.get("num_preemptions_total", 0.0)
        if base_pre is None:
            base_pre = pre
        if pre > base_pre:
            print("STOP: preemptions rose %g -> %g" % (base_pre, pre), flush=True)
            return 3
        kv = m.get("kv_cache_usage_perc", 0.0)
        kv_since = (kv_since or now) if kv > o.kv_limit else None
        if kv_since and now - kv_since >= o.kv_secs:
            print("STOP: KV usage %.0f%% for %ds" % (kv * 100, o.kv_secs), flush=True)
            return 3
        w = m.get("num_requests_waiting", 0.0)
        wait_since = (wait_since or now) if w > o.wait_limit else None
        if wait_since and now - wait_since >= o.wait_secs:
            print("STOP: %d requests waiting for %ds" % (w, o.wait_secs), flush=True)
            return 3
        time.sleep(o.interval)


if __name__ == "__main__":
    sys.exit(main())
