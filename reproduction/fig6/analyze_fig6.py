#!/usr/bin/env python3
"""Analyze Figure 6 Mininet results and generate publication plots + CSV/JSON deliverables."""
import csv
import datetime
import hashlib
import json
import pathlib
import re
import shutil
import statistics
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


EXP_DIR = pathlib.Path("/work/fig6_experiment")
MAIN_DIR = EXP_DIR / "main_10trials"
SENS_DIR = EXP_DIR / "sensitivity_rollback"
AUTHOR_DIR = EXP_DIR / "author_ref"
OUT_DIR = EXP_DIR / "deliverables"

PROTO_ORDER = ["quic", "quack", "tcp", "pep"]
PROTO_STYLE = {
    "quic": {"label": "QUIC E2E", "color": "#ff7f0e", "marker": "P", "ls": (0, (3, 1, 1, 1)), "ms": 6.8, "z": 2},
    "quack": {"label": "QUIC+Sidekick", "color": "#1f77b4", "marker": "X", "ls": "-", "ms": 6.8, "z": 4},
    "tcp": {"label": "TCP E2E", "color": "#d62728", "marker": "D", "ls": (0, (5, 1)), "ms": 5.8, "z": 2},
    "pep": {"label": "TCP+PEP", "color": "#2ca02c", "marker": "*", "ls": (0, (1, 1, 3, 1, 3, 1, 3, 1)), "ms": 8.5, "z": 3},
}
AUTHOR_TARGETS = {
    "pep": [x * 50 for x in range(0, 17)],
    "quack": [x * 50 for x in range(0, 17)],
    "quic": [0, 25, 50, 100, 150, 200, 300, 400, 500],
    "tcp": [0, 25, 50, 100, 150, 200, 300, 400, 500, 600, 700, 800],
}


def collect_ys_median(vals):
    """Exact author collect_ys_median logic (median + lower/upper half medians)."""
    s = sorted(float(v) for v in vals)
    med = statistics.median(s)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        q1 = statistics.median(s[: mid + 1])
    else:
        q1 = statistics.median(s[:mid])
    q3 = statistics.median(s[mid:])
    return med, q1, q3, med - q1, q3 - med


def parse_author_file(path, proto, trials=10, max_x=800):
    """Parse raw author output file into {loss_pct: [goodput_mbps, ...]}."""
    loss = None
    key_index = None
    exitcode_index = None
    data = defaultdict(list)

    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        m = re.search(r"Link2.*loss=(\S+) .*", line)
        if m is not None:
            loss = round(float(m.group(1)) * 100.0)
            continue
        if "time_total" in line:
            keys = line.split()
            key_index = keys.index("time_total") if "time_total" in keys else None
            exitcode_index = keys.index("exitcode") if "exitcode" in keys else None
            continue
        if key_index is None:
            continue
        if (
            line == ""
            or "***" in line
            or "/tmp" in line
            or "No" in line
            or "factor" in line
            or "unaccounted" in line
            or "sudo" in line
        ):
            key_index = None
            exitcode_index = None
            continue
        parts = line.split()
        if exitcode_index is not None and len(parts) <= exitcode_index:
            key_index = None
            exitcode_index = None
            continue
        if "[sidekick]" in parts:
            continue
        try:
            if exitcode_index is not None and int(parts[exitcode_index]) != 0:
                continue
            t = float(parts[key_index])
            if loss is not None:
                data[loss].append(80.0 / t)
        except Exception:
            key_index = None
            exitcode_index = None
            continue

    out = {}
    for x in sorted(v for v in AUTHOR_TARGETS[proto] if v <= max_x):
        vals = data[x][: min(len(data[x]), trials)]
        if vals:
            out[round(x * 0.01, 2)] = vals
    return out


def load_jsonl(path):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def summarize_series(grouped):
    summary = {}
    for proto in PROTO_ORDER:
        pts = []
        losses = sorted(k[1] for k in grouped if k[0] == proto)
        for loss in losses:
            rows = grouped[(proto, loss)]
            gputs = [r["goodput_mbps"] for r in rows]
            elaps = [r["elapsed_s"] for r in rows]
            med, q1, q3, err_l, err_h = collect_ys_median(gputs)
            rec = {
                "protocol": proto,
                "loss_pct": loss,
                "n": len(rows),
                "median_mbps": round(med, 4),
                "q1_mbps": round(q1, 4),
                "q3_mbps": round(q3, 4),
                "err_low": round(err_l, 4),
                "err_high": round(err_h, 4),
                "mean_mbps": round(statistics.mean(gputs), 4),
                "std_mbps": round(statistics.stdev(gputs) if len(gputs) > 1 else 0.0, 4),
                "min_mbps": round(min(gputs), 4),
                "max_mbps": round(max(gputs), 4),
                "median_elapsed_s": round(statistics.median(elaps), 4),
            }
            if proto in ("quic", "quack") and "lost_packets" in rows[0]:
                rec["median_lost_packets"] = round(statistics.median(r["lost_packets"] for r in rows), 1)
                rec["median_early_retrans"] = round(statistics.median(r["early_retransmissions"] for r in rows), 1)
                rec["median_ack_packets"] = round(statistics.median(r["ack_packets"] for r in rows), 1)
                rec["rollbacks_sum"] = sum(r.get("audit_heuristic_rollbacks", 0) or 0 for r in rows)
                nr = [r.get("near_rtt_ms") for r in rows if r.get("near_rtt_ms") is not None]
                mr = [r.get("min_rtt_ms") for r in rows if r.get("min_rtt_ms") is not None]
                rec["median_near_rtt_ms"] = round(statistics.median(nr), 3) if nr else None
                rec["median_min_rtt_ms"] = round(statistics.median(mr), 3) if mr else None
            if proto == "quack" and "sidekick" in rows[0]:
                sk_rows = [r.get("sidekick", {}) for r in rows]
                rec["median_sk_valid"] = round(statistics.median(s.get("valid", 0) for s in sk_rows), 1)
                rec["median_sk_resets"] = round(statistics.median(s.get("resets", 0) for s in sk_rows), 1)
                rec["median_sk_early_lost"] = round(statistics.median(s.get("early_lost", 0) for s in sk_rows), 1)
            pts.append(rec)
        summary[proto] = pts
    return summary


def save_multi(fig, stem):
    for ext in ("png", "svg", "pdf"):
        kwargs = {"bbox_inches": "tight"}
        if ext == "png":
            kwargs["dpi"] = 220
        fig.savefig(OUT_DIR / f"{stem}.{ext}", **kwargs)
    plt.close(fig)


def plot_panel(ax, summary, show_bands=True, title=None):
    for proto in PROTO_ORDER:
        pts = summary.get(proto, [])
        if not pts:
            continue
        st = PROTO_STYLE[proto]
        xs = [p["loss_pct"] for p in pts]
        ys = [p["median_mbps"] for p in pts]
        el = [p["err_low"] for p in pts]
        eh = [p["err_high"] for p in pts]
        q1s = [p["q1_mbps"] for p in pts]
        q3s = [p["q3_mbps"] for p in pts]
        if show_bands:
            ax.fill_between(xs, q1s, q3s, color=st["color"], alpha=0.10, zorder=st["z"] - 1)
        ax.errorbar(
            xs, ys, yerr=[el, eh],
            label=st["label"],
            color=st["color"],
            marker=st["marker"],
            markersize=st["ms"],
            linewidth=2.2,
            linestyle=st["ls"],
            capsize=3.5,
            elinewidth=1.4,
            zorder=st["z"],
        )
    ax.set_xlim(-0.15, 8.15)
    ax.set_ylim(0.0, 10.2)
    ax.set_xticks(np.arange(0, 8.5, 1.0))
    ax.set_yticks(np.arange(0, 11, 2))
    ax.grid(True, linestyle=":", alpha=0.55)
    ax.set_xlabel("Near-Segment Loss Rate % (Link 1: 1 ms / 100 Mbit/s, Link 2: 25 ms / 10 Mbit/s)", fontsize=10.5)
    ax.set_ylabel("Goodput (Mbit/s)", fontsize=10.5)
    if title:
        ax.set_title(title, fontsize=11.5, fontweight="bold", pad=8)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({
        "font.size": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })

    main_rows = load_jsonl(MAIN_DIR / "trials.jsonl")
    sens_rows = load_jsonl(SENS_DIR / "trials.jsonl")
    if not main_rows:
        raise RuntimeError(f"no trials found in {MAIN_DIR / 'trials.jsonl'}")

    grouped = defaultdict(list)
    for r in main_rows:
        grouped[(r["protocol"], round(float(r["loss_pct"]), 2))].append(r)
    measured_summary = summarize_series(grouped)

    author_grouped = defaultdict(list)
    for proto in PROTO_ORDER:
        ap = AUTHOR_DIR / f"{proto}.txt"
        parsed = parse_author_file(ap, proto, trials=10, max_x=800)
        for loss, vals in parsed.items():
            for i, g in enumerate(vals):
                author_grouped[(proto, loss)].append({"protocol": proto, "loss_pct": loss, "trial": i, "goodput_mbps": g, "elapsed_s": 80.0 / g})
    author_summary = summarize_series(author_grouped)

    # 1. Measured Figure 6
    fig, ax = plt.subplots(figsize=(9.2, 4.7))
    plot_panel(ax, measured_summary, show_bands=True)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, 1.15), ncol=4, frameon=True, fontsize=10)
    fig.text(
        0.5, -0.02,
        "Independent Sidekick quiche (commit 53b4ace) | 10,000,000 B payload | 10 trials/pt (median & Q1–Q3)",
        ha="center", fontsize=8.8, color="#444444",
    )
    save_multi(fig, "fig6_measured")

    # 2. Comparison side-by-side with Author
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.6, 4.8), sharey=True)
    plot_panel(ax1, measured_summary, show_bands=True, title="Our Independent Implementation (10 MB, n=10)")
    plot_panel(ax2, author_summary, show_bands=True, title="Yuan et al. NSDI '24 Author Data (10 MiB*, n=10)")
    ax2.set_ylabel("")
    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 1.01), ncol=4, frameon=True, fontsize=10.5)
    fig.text(
        0.5, -0.02,
        "*Author script transmits 10 MiB (10,485,760 B) while computing 80/time_total (~4.63% lower numeric scale); author QUIC E2E at 5% has n=6.",
        ha="center", fontsize=8.8, color="#444444",
    )
    fig.tight_layout(rect=[0, 0.03, 1, 0.92])
    save_multi(fig, "fig6_comparison_with_author")

    # 3. Diagnostics Figure (3 panels)
    fig, (da, db, dc) = plt.subplots(1, 3, figsize=(15.4, 4.5))
    # Panel (a): Ratios
    pep_map = {p["loss_pct"]: p["median_mbps"] for p in measured_summary["pep"]}
    quic_map = {p["loss_pct"]: p["median_mbps"] for p in measured_summary["quic"]}
    qk_pts = measured_summary["quack"]
    xs_pep = [p["loss_pct"] for p in qk_pts if p["loss_pct"] in pep_map]
    ys_pep = [p["median_mbps"] / pep_map[p["loss_pct"]] for p in qk_pts if p["loss_pct"] in pep_map]
    xs_quic = [p["loss_pct"] for p in qk_pts if p["loss_pct"] in quic_map]
    ys_quic = [p["median_mbps"] / quic_map[p["loss_pct"]] for p in qk_pts if p["loss_pct"] in quic_map]
    da.axhline(1.0, color="#555555", linestyle=":", linewidth=1.2)
    da.plot(xs_pep, ys_pep, color="#d62728", marker="D", linewidth=2.0, label="QUIC+Sidekick / TCP+PEP")
    ax_sp = da.twinx()
    ax_sp.plot(xs_quic, ys_quic, color="#ff7f0e", marker="o", linestyle="--", linewidth=2.0, label="QUIC+Sidekick / QUIC E2E")
    da.set_title("(a) Relative Goodput & Speedup", fontsize=10.5, fontweight="bold")
    da.set_xlabel("Near-Segment Loss (%)")
    da.set_ylabel("Ratio vs TCP+PEP", color="#d62728")
    ax_sp.set_ylabel("Speedup vs QUIC E2E (x)", color="#ff7f0e")
    da.set_ylim(0.5, max(1.55, max(ys_pep) * 1.15))
    ax_sp.set_ylim(0.0, max(ys_quic) * 1.18)
    da.grid(True, linestyle=":", alpha=0.5)
    h1, l1 = da.get_legend_handles_labels()
    h2, l2 = ax_sp.get_legend_handles_labels()
    da.legend(h1 + h2, l1 + l2, loc="upper left", fontsize=8.2)

    # Panel (b): Sidekick telemetry
    xs_sk = [p["loss_pct"] for p in qk_pts]
    early_l = [p["median_sk_early_lost"] for p in qk_pts]
    resets = [p["median_sk_resets"] for p in qk_pts]
    valid_sk = [p["median_sk_valid"] for p in qk_pts]
    db.plot(xs_sk, early_l, color="#d62728", marker="D", linewidth=2.0, label="early_lost pkts (med)")
    db.plot(xs_sk, valid_sk, color="#1f77b4", marker="^", linestyle=":", linewidth=1.8, label="valid quACKs (med)")
    db_r = db.twinx()
    db_r.plot(xs_sk, resets, color="#2ca02c", marker="s", linestyle="--", linewidth=1.8, label="Robin resets (med)")
    db_r.set_ylim(-0.3, max(4.0, max(resets) * 1.4))
    db.set_title("(b) Sidekick Telemetry vs Loss", fontsize=10.5, fontweight="bold")
    db.set_xlabel("Near-Segment Loss (%)")
    db.set_ylabel("Packet / quACK Count")
    db_r.set_ylabel("Robin Resets", color="#2ca02c")
    db.grid(True, linestyle=":", alpha=0.5)
    h1, l1 = db.get_legend_handles_labels()
    h2, l2 = db_r.get_legend_handles_labels()
    db.legend(h1 + h2, l1 + l2, loc="upper left", fontsize=8.2)

    # Panel (c): Sensitivity (OFF vs ON at 1% and 4%)
    sens_grouped = defaultdict(list)
    for r in sens_rows:
        sens_grouped[(r["protocol"], round(float(r["loss_pct"]), 2))].append(r)

    labels_c = ["QUIC\n1%", "QUIC+SK\n1%", "QUIC\n4%", "QUIC+SK\n4%"]
    keys_c = [("quic", 1.0), ("quack", 1.0), ("quic", 4.0), ("quack", 4.0)]
    off_meds = []
    on_meds = []
    on_rbs = []
    for pr, ls in keys_c:
        p_off = next(p for p in measured_summary[pr] if abs(p["loss_pct"] - ls) < 1e-6)
        off_meds.append(p_off["median_mbps"])
        rows_on = sens_grouped[(pr, ls)]
        on_meds.append(statistics.median(r["goodput_mbps"] for r in rows_on) if rows_on else 0.0)
        on_rbs.append(round(statistics.mean(r.get("audit_heuristic_rollbacks", 0) or 0 for r in rows_on), 1) if rows_on else 0.0)
    x_pos = np.arange(len(labels_c))
    w = 0.35
    b1 = dc.bar(x_pos - w / 2, off_meds, w, color="#4c72b0", label="Rollback OFF (Paper PA-CUBIC)")
    b2 = dc.bar(x_pos + w / 2, on_meds, w, color="#dd8452", label="Rollback ON (Heuristic)")
    for rect, rb in zip(b2, on_rbs):
        dc.text(rect.get_x() + rect.get_width() / 2, rect.get_height() + 0.15, f"rb={rb:.0f}", ha="center", va="bottom", fontsize=7.8)
    dc.set_xticks(x_pos)
    dc.set_xticklabels(labels_c, fontsize=9)
    dc.set_ylim(0, 11.4)
    dc.set_ylabel("Median Goodput (Mbit/s)")
    dc.set_title("(c) CUBIC Rollback Sensitivity", fontsize=10.5, fontweight="bold")
    dc.grid(True, axis="y", linestyle=":", alpha=0.5)
    dc.legend(loc="upper right", fontsize=8.0)

    fig.tight_layout()
    save_multi(fig, "fig6_diagnostics")

    # 4. CSV outputs
    summary_fields = [
        "protocol", "loss_pct", "n", "median_mbps", "q1_mbps", "q3_mbps", "err_low", "err_high",
        "mean_mbps", "std_mbps", "min_mbps", "max_mbps", "median_elapsed_s",
        "median_lost_packets", "median_early_retrans", "median_ack_packets", "rollbacks_sum",
        "median_near_rtt_ms", "median_min_rtt_ms", "median_sk_valid", "median_sk_resets", "median_sk_early_lost",
    ]
    with (OUT_DIR / "fig6_summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=summary_fields, extrasaction="ignore")
        w.writeheader()
        for pr in PROTO_ORDER:
            for row in measured_summary[pr]:
                w.writerow({k: row.get(k, "") for k in summary_fields})

    author_fields = ["protocol", "loss_pct", "n", "median_mbps", "q1_mbps", "q3_mbps", "err_low", "err_high", "mean_mbps", "std_mbps", "min_mbps", "max_mbps"]
    with (OUT_DIR / "fig6_author_summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=author_fields, extrasaction="ignore")
        w.writeheader()
        for pr in PROTO_ORDER:
            for row in author_summary[pr]:
                w.writerow({k: row.get(k, "") for k in author_fields})

    trial_fields = [
        "protocol", "loss_pct", "trial", "cubic_rollback", "bytes", "elapsed_s", "transfer_s",
        "goodput_mbps", "verified", "sha256", "ack_packets", "lost_packets", "early_retransmissions",
        "audit_heuristic_rollbacks", "near_rtt_ms", "min_rtt_ms", "sk_valid", "sk_resets", "sk_early_lost", "timestamp_utc",
    ]
    with (OUT_DIR / "fig6_trials.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=trial_fields)
        w.writeheader()
        for r in main_rows:
            sk = r.get("sidekick") or {}
            row = {k: r.get(k, "") for k in trial_fields}
            row["sk_valid"] = sk.get("valid", "")
            row["sk_resets"] = sk.get("resets", "")
            row["sk_early_lost"] = sk.get("early_lost", "")
            w.writerow(row)

    sens_rows_out = []
    for pr, ls in keys_c:
        p_off = next(p for p in measured_summary[pr] if abs(p["loss_pct"] - ls) < 1e-6)
        rows_on = sens_grouped[(pr, ls)]
        med_on, q1_on, q3_on, _, _ = collect_ys_median([r["goodput_mbps"] for r in rows_on])
        sens_rows_out.append({
            "protocol": pr,
            "loss_pct": ls,
            "n_off": p_off["n"],
            "median_off_mbps": p_off["median_mbps"],
            "q1_off_mbps": p_off["q1_mbps"],
            "q3_off_mbps": p_off["q3_mbps"],
            "n_on": len(rows_on),
            "median_on_mbps": round(med_on, 4),
            "q1_on_mbps": round(q1_on, 4),
            "q3_on_mbps": round(q3_on, 4),
            "mean_rollbacks_on": round(statistics.mean(r.get("audit_heuristic_rollbacks", 0) or 0 for r in rows_on), 2),
        })
    with (OUT_DIR / "fig6_sensitivity.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(sens_rows_out[0].keys()))
        w.writeheader()
        w.writerows(sens_rows_out)

    # 5. Runtime breakdown per protocol and overall wall-clock
    def parse_utc(ts):
        return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)

    def summarize_runtime(rows):
        elaps = [float(r["elapsed_s"]) for r in rows if r.get("elapsed_s") is not None]
        ts_list = sorted(parse_utc(r["timestamp_utc"]) for r in rows if r.get("timestamp_utc"))
        wall_s = (ts_list[-1] - ts_list[0]).total_seconds() if len(ts_list) >= 2 else sum(elaps)
        return {
            "trials": len(rows),
            "transfer_sum_s": round(sum(elaps), 2),
            "wall_span_s": round(wall_s, 2),
            "min_elapsed_s": round(min(elaps), 2) if elaps else None,
            "median_elapsed_s": round(statistics.median(elaps), 2) if elaps else None,
            "max_elapsed_s": round(max(elaps), 2) if elaps else None,
            "first_utc": ts_list[0].strftime("%Y-%m-%dT%H:%M:%SZ") if ts_list else None,
            "last_utc": ts_list[-1].strftime("%Y-%m-%dT%H:%M:%SZ") if ts_list else None,
        }

    runtime_summary = {
        "by_protocol": {pr: summarize_runtime([r for r in main_rows if r["protocol"] == pr]) for pr in PROTO_ORDER},
        "main_sweep": summarize_runtime(main_rows),
        "sensitivity_rollback": summarize_runtime(sens_rows),
    }
    env_meta = json.loads((MAIN_DIR / "environment.json").read_text()) if (MAIN_DIR / "environment.json").exists() else {}
    sens_comp = json.loads((SENS_DIR / "completed.json").read_text()) if (SENS_DIR / "completed.json").exists() else {}
    if env_meta.get("started_utc") and sens_comp.get("finished_utc"):
        total_wall = (parse_utc(sens_comp["finished_utc"]) - parse_utc(env_meta["started_utc"])).total_seconds()
        runtime_summary["overall_wall_s"] = round(total_wall, 2)
        runtime_summary["overall_started_utc"] = env_meta["started_utc"]
        runtime_summary["overall_finished_utc"] = sens_comp["finished_utc"]

    # 6. Copy provenance metadata + write combined JSON + SHA256 manifest
    for src, dst_name in [
        (MAIN_DIR / "environment.json", "environment.json"),
        (MAIN_DIR / "ping_calibration.json", "ping_calibration.json"),
        (MAIN_DIR / "completed.json", "completed.json"),
        (SENS_DIR / "completed.json", "sensitivity_completed.json"),
    ]:
        if src.exists():
            shutil.copy2(src, OUT_DIR / dst_name)

    report_data = {
        "measured_summary": measured_summary,
        "author_summary": author_summary,
        "sensitivity": sens_rows_out,
        "runtime_summary": runtime_summary,
        "main_trials_count": len(main_rows),
        "sensitivity_trials_count": len(sens_rows),
    }
    (OUT_DIR / "fig6_report_data.json").write_text(json.dumps(report_data, ensure_ascii=False, indent=2) + "\n")

    manifest = {}
    for p in sorted(OUT_DIR.iterdir()):
        if p.is_file() and p.name != "manifest.json":
            manifest[p.name] = {
                "bytes": p.stat().st_size,
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(f"ANALYZE_DONE files={len(manifest)} main_trials={len(main_rows)} sens_trials={len(sens_rows)}")


if __name__ == "__main__":
    main()
