#!/usr/bin/env python3
import json
import pathlib
import statistics
import sys
from collections import defaultdict

out_dir = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path("/work/fig6_experiment/main_10trials")
trials_path = out_dir / "trials.jsonl"
if not trials_path.exists():
    print("NO_TRIALS_YET")
    sys.exit(0)

by_key = defaultdict(list)
for line in trials_path.read_text().splitlines():
    if not line.strip():
        continue
    r = json.loads(line)
    by_key[(r["protocol"], float(r["loss_pct"]))].append(r)

total = sum(len(v) for v in by_key.values())
print(f"TOTAL_COMPLETED={total}")
for proto in ["quack", "pep", "quic", "tcp"]:
    pts = [(l, by_key[(proto, l)]) for (p, l) in sorted(by_key) if p == proto]
    if not pts:
        continue
    summary = ", ".join(
        f"{l:.2f}%:{len(rs)}({statistics.median([r['goodput_mbps'] for r in rs]):.2f})"
        for l, rs in pts
    )
    print(f"  {proto}: {summary}")
