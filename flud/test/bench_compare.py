#!/usr/bin/env python3
"""
Compare two flud benchmark result files (fileop_benchmark.py or
dht_benchmark.py JSON) and report per-phase deltas.

  poetry run python3 flud/test/bench_compare.py BEFORE.json AFTER.json \\
      [--threshold 0.10] [--fail-on-regression]

For each phase present in both runs, prints the before/after value and the
after/before ratio for the key metrics.  A metric regresses when it moves in
the bad direction by more than --threshold (default 10%).  With
--fail-on-regression the exit status is 1 if anything regressed.
"""

import argparse
import json
import sys

# (label, getter, lower_is_better)
FILEOP_METRICS = [
    ("wall_s", lambda p: p.get("wall_seconds"), True),
    ("p50_s", lambda p: (p.get("latency_seconds") or {}).get("p50"), True),
    ("p95_s", lambda p: (p.get("latency_seconds") or {}).get("p95"), True),
    ("MB/s", lambda p: p.get("throughput_mb_s"), False),
    ("files/s", lambda p: p.get("files_per_s"), False),
    ("req/file", lambda p: p.get("requests_per_file"), True),
    ("tcp_conn", lambda p: (p.get("transport") or {}).get("tcp_connects"), True),
    ("wire_amp", lambda p: p.get("wire_amplification"), True),
    ("store_amp", lambda p: p.get("storage_amplification"), True),
    ("cli_cpu_s", lambda p: p.get("client_cpu_seconds"), True),
    ("failed", lambda p: p.get("failed"), True),
]

DHT_METRICS = [
    ("p50_s", lambda p: (p.get("latency_seconds") or {}).get("p50"), True),
    ("p95_s", lambda p: (p.get("latency_seconds") or {}).get("p95"), True),
    ("ops/s", lambda p: p.get("ops_per_second"), False),
    ("rpcs", lambda p: _mean_op(p, "rpc_attempts"), True),
    ("queried", lambda p: _mean_op(p, "queried_node_count"), True),
    ("failed", lambda p: p.get("failed_ops"), True),
]


def _mean_op(phase, key):
    ops = phase.get("operations") or []
    values = [op.get(key) for op in ops if op.get(key) is not None]
    return sum(values) / len(values) if values else None


def _phase_key(data, phase):
    if data.get("benchmark") == "fileop":
        return "%s/%s" % (phase.get("workload"), phase.get("phase"))
    ctx = ((phase.get("operations") or [{}])[0].get("context") or {})
    return "%s/%s" % (phase.get("name"), ctx.get("routing_state", ""))


def _fmt(v):
    if v is None:
        return "-"
    if isinstance(v, float):
        if abs(v) >= 100:
            return "%.0f" % v
        if abs(v) >= 1:
            return "%.2f" % v
        return "%.3f" % v
    return str(v)


def compare(before, after, threshold):
    metrics = FILEOP_METRICS if after.get("benchmark") == "fileop" else DHT_METRICS
    bphases = {_phase_key(before, p): p for p in before.get("phases", [])}
    aphases = {_phase_key(after, p): p for p in after.get("phases", [])}
    regressions = []
    rows = []
    for key in aphases:
        if key not in bphases:
            continue
        b, a = bphases[key], aphases[key]
        for label, get, lower_better in metrics:
            bv, av = get(b), get(a)
            if bv is None and av is None:
                continue
            ratio = None
            flag = ""
            if isinstance(bv, (int, float)) and isinstance(av, (int, float)):
                if bv:
                    ratio = av / bv
                    worse = ratio > 1 + threshold if lower_better else ratio < 1 - threshold
                    better = ratio < 1 - threshold if lower_better else ratio > 1 + threshold
                    flag = "REGRESSED" if worse else ("improved" if better else "")
                elif av and lower_better:
                    flag = "REGRESSED"
                if flag == "REGRESSED":
                    regressions.append((key, label, bv, av))
            rows.append((key, label, _fmt(bv), _fmt(av),
                         ("%.2fx" % ratio) if ratio is not None else "-", flag))
    return rows, regressions, sorted(set(bphases) ^ set(aphases))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("--threshold", type=float, default=0.10)
    p.add_argument("--fail-on-regression", action="store_true")
    args = p.parse_args(argv)
    with open(args.before) as f:
        before = json.load(f)
    with open(args.after) as f:
        after = json.load(f)
    print("before: %s (%s)" % (args.before, (before.get("git_commit") or "?")[:10]))
    print("after:  %s (%s)" % (args.after, (after.get("git_commit") or "?")[:10]))
    rows, regressions, unmatched = compare(before, after, args.threshold)
    widths = [max(len(str(r[i])) for r in rows + [("phase", "metric", "before", "after", "ratio", "")])
              for i in range(6)]
    header = ("phase", "metric", "before", "after", "ratio", "")
    last = None
    for row in [header] + rows:
        if row is not header and row[0] != last and last is not None:
            print()
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())
        last = row[0] if row is not header else None
    if unmatched:
        print("\nphases only in one run: %s" % ", ".join(unmatched))
    print("\n%d regression(s) beyond %.0f%%" % (len(regressions), args.threshold * 100))
    if regressions and args.fail_on_regression:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
