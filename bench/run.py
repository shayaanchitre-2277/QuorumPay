"""Reproducible benchmark runner exporting JSON, CSV, and matplotlib comparison charts.

Usage:
    python -m bench.run --modes naive,resilient --seeds 1,2,3
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench import scenarios  # noqa: E402

RESULTS_DIR = ROOT / "bench" / "results"
CSV_COLUMNS = [
    "scenario",
    "mode",
    "seed",
    "requests_sent",
    "logical_requests",
    "total_txns",
    "confirmed_txns",
    "pending_count",
    "duplicate_debits",
    "duplicate_credits",
    "balance_discrepancy_paise",
    "cross_ledger_imbalance_paise",
    "lost_accepted_records",
    "stranded_accepted",
    "reconciliation_success_rate",
    "correct_escalations",
    "convergence_time_ms",
    "accept_p50_ms",
    "accept_p95_ms",
    "settle_p50_ms",
    "settle_p95_ms",
    "throughput_tps",
    "confirmed_tps",
    "availability_pct",
    "recovery_health_ms",
    "recovery_backlog_ms",
    "invariants_ok",
    "notes",
]


def _median_range(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return {"median": None, "min": None, "max": None}
    return {
        "median": round(float(statistics.median(vals)), 2),
        "min": round(float(min(vals)), 2),
        "max": round(float(max(vals)), 2),
    }


def _summarize_mixed(records: list[dict[str, Any]], modes: list[str]) -> dict[str, Any]:
    keys = [
        "duplicate_debits",
        "duplicate_credits",
        "balance_discrepancy_paise",
        "cross_ledger_imbalance_paise",
        "lost_accepted_records",
        "stranded_accepted",
        "convergence_time_ms",
        "accept_p50_ms",
        "accept_p95_ms",
        "settle_p50_ms",
        "settle_p95_ms",
        "throughput_tps",
        "confirmed_tps",
        "availability_pct",
    ]
    summary: dict[str, Any] = {}
    for mode in modes:
        subset = [r for r in records if r["scenario"] == "MIXED" and r["mode"] == mode]
        if not subset:
            continue
        summary[mode] = {k: _median_range(subset, k) for k in keys}
    return summary


def _write_charts(
    mixed_summary: dict[str, Any], out_dir: Path
) -> tuple[Path, Path]:
    fault_path = out_dir / "comparison_faults.png"
    latency_path = out_dir / "comparison_latency.png"

    modes = [m for m in ("naive", "resilient") if m in mixed_summary]
    colors = {"naive": "#d9534f", "resilient": "#2b8a3e"}

    # Chart 1: Correctness / Fault Metrics (Mixed median)
    fault_metrics = [
        ("duplicate_debits", "Duplicate\nDebits"),
        ("duplicate_credits", "Duplicate\nCredits"),
        ("stranded_accepted", "Stranded\nAccepted"),
        ("lost_accepted_records", "Lost\nAccepted"),
    ]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5))
    x = list(range(len(fault_metrics)))
    width = 0.35
    for idx, mode in enumerate(modes):
        vals = [mixed_summary[mode][k]["median"] or 0 for k, _ in fault_metrics]
        pos = [p + (idx - (len(modes) - 1) / 2) * width for p in x]
        bars = axes[0].bar(pos, vals, width, label=mode.title(), color=colors.get(mode, "#555"))
        axes[0].bar_label(bars, fmt="%.1f", fontsize=8, padding=2)
    axes[0].set_xticks(x)
    axes[0].set_xticklabels([lbl for _, lbl in fault_metrics], fontsize=9)
    axes[0].set_ylabel("Count (median across seeds)")
    axes[0].set_title("Mixed Faults: Duplicate, Stranded & Lost Effects")
    axes[0].legend()
    axes[0].grid(axis="y", alpha=0.3)

    money_metrics = [
        ("balance_discrepancy_paise", "Balance\nDiscrepancy (₹)"),
        ("cross_ledger_imbalance_paise", "Cross-Ledger\nImbalance (₹)"),
    ]
    xm = list(range(len(money_metrics)))
    for idx, mode in enumerate(modes):
        vals = [(mixed_summary[mode][k]["median"] or 0) / 100.0 for k, _ in money_metrics]
        pos = [p + (idx - (len(modes) - 1) / 2) * width for p in xm]
        bars = axes[1].bar(pos, vals, width, label=mode.title(), color=colors.get(mode, "#555"))
        axes[1].bar_label(bars, fmt="%.2f", fontsize=8, padding=2)
    axes[1].set_xticks(xm)
    axes[1].set_xticklabels([lbl for _, lbl in money_metrics], fontsize=9)
    axes[1].set_ylabel("Amount in INR (median across seeds)")
    axes[1].set_title("Mixed Faults: Monetary Discrepancy")
    axes[1].legend()
    axes[1].grid(axis="y", alpha=0.3)

    fig.suptitle("payrecon Benchmark — Naive vs. Resilient (MIXED Scenario Median)")
    fig.tight_layout()
    fig.savefig(fault_path, dpi=150)
    plt.close(fig)

    # Chart 2: Latency & Throughput (honest cost of durable 2PC)
    lat_metrics = [
        ("accept_p50_ms", "Accept p50"),
        ("accept_p95_ms", "Accept p95"),
        ("settle_p50_ms", "Settle p50"),
        ("settle_p95_ms", "Settle p95"),
    ]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5))
    xl = list(range(len(lat_metrics)))
    for idx, mode in enumerate(modes):
        vals = [mixed_summary[mode][k]["median"] or 0 for k, _ in lat_metrics]
        pos = [p + (idx - (len(modes) - 1) / 2) * width for p in xl]
        bars = axes[0].bar(pos, vals, width, label=mode.title(), color=colors.get(mode, "#555"))
        axes[0].bar_label(bars, fmt="%.0f", fontsize=8, padding=2)
    axes[0].set_xticks(xl)
    axes[0].set_xticklabels([lbl for _, lbl in lat_metrics], fontsize=9)
    axes[0].set_ylabel("Latency (ms, median across seeds)")
    axes[0].set_title("Mixed Scenario Latency (Accept vs Settle)")
    axes[0].legend()
    axes[0].grid(axis="y", alpha=0.3)

    tps_metrics = [
        ("throughput_tps", "Terminal TPS"),
        ("confirmed_tps", "Confirmed TPS"),
    ]
    xt = list(range(len(tps_metrics)))
    for idx, mode in enumerate(modes):
        vals = [mixed_summary[mode][k]["median"] or 0 for k, _ in tps_metrics]
        pos = [p + (idx - (len(modes) - 1) / 2) * width for p in xt]
        bars = axes[1].bar(pos, vals, width, label=mode.title(), color=colors.get(mode, "#555"))
        axes[1].bar_label(bars, fmt="%.2f", fontsize=8, padding=2)
    axes[1].set_xticks(xt)
    axes[1].set_xticklabels([lbl for _, lbl in tps_metrics], fontsize=9)
    axes[1].set_ylabel("Transactions / sec (median across seeds)")
    axes[1].set_title("Mixed Scenario Throughput")
    axes[1].legend()
    axes[1].grid(axis="y", alpha=0.3)

    fig.suptitle("payrecon Benchmark — Latency & Throughput Trade-off (MIXED)")
    fig.tight_layout()
    fig.savefig(latency_path, dpi=150)
    plt.close(fig)

    return fault_path, latency_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run payrecon Naive vs Resilient benchmark.")
    parser.add_argument("--modes", default="naive,resilient")
    parser.add_argument("--seeds", default="1,2,3")
    parser.add_argument("--out-dir", default=str(RESULTS_DIR))
    args = parser.parse_args(argv)

    modes = [m.strip().lower() for m in args.modes.split(",") if m.strip()]
    seeds = [int(s.strip()) for s in args.seeds.split(",") if s.strip()]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    runners = [
        ("S1", scenarios.run_s1),
        ("S2", scenarios.run_s2),
        ("S3", scenarios.run_s3),
        ("S4", scenarios.run_s4),
        ("S5", scenarios.run_s5),
        ("S6", scenarios.run_s6),
    ]

    try:
        for name, fn in runners:
            for mode in modes:
                print(f"[bench] running {name} mode={mode} seed=1 ...", flush=True)
                rec = fn(mode, seed=1)
                records.append(rec)
                print(
                    f"[bench] done {name}/{mode}: dup_d={rec['duplicate_debits']} "
                    f"dup_c={rec['duplicate_credits']} bal_disc={rec['balance_discrepancy_paise']} "
                    f"x_imb={rec['cross_ledger_imbalance_paise']} stranded={rec['stranded_accepted']} "
                    f"inv_ok={rec['invariants_ok']}",
                    flush=True,
                )

        for seed in seeds:
            for mode in modes:
                print(f"[bench] running MIXED mode={mode} seed={seed} ...", flush=True)
                rec = scenarios.run_mixed(mode, seed=seed)
                records.append(rec)
                print(
                    f"[bench] done MIXED/{mode}/seed={seed}: dup_d={rec['duplicate_debits']} "
                    f"dup_c={rec['duplicate_credits']} bal_disc={rec['balance_discrepancy_paise']} "
                    f"x_imb={rec['cross_ledger_imbalance_paise']} stranded={rec['stranded_accepted']} "
                    f"inv_ok={rec['invariants_ok']}",
                    flush=True,
                )
    finally:
        # Restore live stack cleanly to resilient mode with no active chaos.
        try:
            scenarios.reset_and_seed("resilient", customer_opening=1_000_000)
        except Exception as exc:  # noqa: BLE001
            print(f"[bench] warning: could not restore resilient mode: {exc}", flush=True)

    mixed_summary = _summarize_mixed(records, modes)
    raw_payload = {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "modes": modes,
        "seeds": seeds,
        "records": records,
        "mixed_summary": mixed_summary,
    }

    raw_path = out_dir / "benchmark_raw.json"
    raw_path.write_text(json.dumps(raw_payload, indent=2), encoding="utf-8")

    # Add flat MIXED_MEDIAN summary rows to CSV for easy inspection.
    csv_rows = list(records)
    for mode in modes:
        if mode not in mixed_summary:
            continue
        ms = mixed_summary[mode]
        row: dict[str, Any] = {col: "" for col in CSV_COLUMNS}
        row["scenario"] = "MIXED_MEDIAN"
        row["mode"] = mode
        row["seed"] = f"{','.join(str(s) for s in seeds)}"
        for k, stats in ms.items():
            if stats["median"] is not None:
                row[k] = stats["median"]
        row["notes"] = (
            f"range dup_d=[{ms['duplicate_debits']['min']},{ms['duplicate_debits']['max']}] "
            f"bal_disc=[{ms['balance_discrepancy_paise']['min']},{ms['balance_discrepancy_paise']['max']}]"
        )
        csv_rows.append(row)

    csv_path = out_dir / "benchmark_summary.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for r in csv_rows:
            writer.writerow({k: r.get(k, "") for k in CSV_COLUMNS})

    fault_png, lat_png = _write_charts(mixed_summary, out_dir)
    print(f"[bench] wrote {raw_path}", flush=True)
    print(f"[bench] wrote {csv_path}", flush=True)
    print(f"[bench] wrote {fault_png}", flush=True)
    print(f"[bench] wrote {lat_png}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
