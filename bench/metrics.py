"""Independent benchmark metric computation directly from raw SQLite databases.

Never trusts service-reported totals. Opens switch.db, issuer.db, acquirer.db,
and reconciler.db with ``PRAGMA query_only=ON``.

Note on I4 clearing identity: whenever I1 holds on each bank (every ledger
sums to zero), ``issuer CLEARING + acquirer CLEARING`` equals
``-(sum of all non-CLEARING customer/merchant deltas)``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from bench.workload import RequestResult, logical_expected_outcomes, percentile
from scripts.verify_invariants import open_readonly, verify_all


def _parse_iso(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(normalized)


def _read_db_tables(
    switch_db: str | Path,
    issuer_db: str | Path,
    acquirer_db: str | Path,
    recon_db: str | Path | None = None,
) -> dict[str, Any]:
    s_conn = open_readonly(switch_db)
    i_conn = open_readonly(issuer_db)
    a_conn = open_readonly(acquirer_db)
    r_conn = open_readonly(recon_db) if recon_db and Path(recon_db).exists() else None
    try:
        txns = [dict(r) for r in s_conn.execute("SELECT * FROM transactions").fetchall()]
        outbox = [dict(r) for r in s_conn.execute("SELECT * FROM outbox").fetchall()]
        iss_accts = [dict(r) for r in i_conn.execute("SELECT * FROM accounts").fetchall()]
        acq_accts = [dict(r) for r in a_conn.execute("SELECT * FROM accounts").fetchall()]
        iss_entries = [dict(r) for r in i_conn.execute("SELECT * FROM ledger_entries").fetchall()]
        acq_entries = [dict(r) for r in a_conn.execute("SELECT * FROM ledger_entries").fetchall()]
        discs = (
            [dict(r) for r in r_conn.execute("SELECT * FROM discrepancies").fetchall()]
            if r_conn is not None
            else []
        )
        return {
            "txns": txns,
            "outbox": outbox,
            "iss_accts": iss_accts,
            "acq_accts": acq_accts,
            "iss_entries": iss_entries,
            "acq_entries": acq_entries,
            "discs": discs,
        }
    finally:
        s_conn.close()
        i_conn.close()
        a_conn.close()
        if r_conn is not None:
            r_conn.close()


def compute_metrics(
    *,
    mode: str,
    scenario: str,
    seed: int | str,
    results: list[RequestResult],
    wall_seconds: float,
    switch_db: str | Path,
    issuer_db: str | Path,
    acquirer_db: str | Path,
    recon_db: str | Path | None = None,
    convergence_time_ms: float | None = None,
    recovery_health_ms: float | None = None,
    recovery_backlog_ms: float | None = None,
    allow_in_flight_i4: bool = False,
    notes: str = "",
) -> dict[str, Any]:
    """Compute all Section 4 metrics directly from raw SQLite tables."""
    data = _read_db_tables(switch_db, issuer_db, acquirer_db, recon_db)
    txns_by_id = {str(t["txn_id"]): t for t in data["txns"]}
    txn_to_ref = {
        str(t["txn_id"]): (str(t["client_ref"]) if t.get("client_ref") else str(t["txn_id"]))
        for t in data["txns"]
    }

    # Duplicate effects: sum over (client_ref, account) of max(0, postings - 1)
    # Exclude CLEARING contra-entries.
    debit_counts: dict[tuple[str, str], int] = {}
    for e in data["iss_entries"]:
        acct = str(e["account_id"])
        if acct == "CLEARING":
            continue
        ref = txn_to_ref.get(str(e["txn_id"]), str(e["txn_id"]))
        key = (ref, acct)
        debit_counts[key] = debit_counts.get(key, 0) + 1
    duplicate_debits = sum(max(0, c - 1) for c in debit_counts.values())

    credit_counts: dict[tuple[str, str], int] = {}
    for e in data["acq_entries"]:
        acct = str(e["account_id"])
        if acct == "CLEARING":
            continue
        ref = txn_to_ref.get(str(e["txn_id"]), str(e["txn_id"]))
        key = (ref, acct)
        credit_counts[key] = credit_counts.get(key, 0) + 1
    duplicate_credits = sum(max(0, c - 1) for c in credit_counts.values())

    # Expected vs actual balance discrepancy (PENDING excluded & counted separately)
    outcomes = logical_expected_outcomes(results, txns_by_id)
    pending_count = sum(1 for o in outcomes.values() if o["outcome"] == "PENDING")

    expected_delta_iss: dict[str, int] = {}
    expected_delta_acq: dict[str, int] = {}
    pending_refs: set[str] = set()
    for ref, o in outcomes.items():
        if o["outcome"] == "PENDING":
            pending_refs.add(ref)
            continue
        if o["outcome"] == "CONFIRMED":
            amt = int(o["amount_paise"])
            da = str(o["debit_account"])
            ca = str(o["credit_account"])
            expected_delta_iss[da] = expected_delta_iss.get(da, 0) - amt
            expected_delta_acq[ca] = expected_delta_acq.get(ca, 0) + amt

    # Exclude pending accounts' uncertain in-flight postings? Blueprint says:
    # "Expected = opening balance plus one effect for each request the client was told succeeded,
    # none for failed; PENDING is excluded and counted separately."
    balance_discrepancy = 0
    for acct in data["iss_accts"]:
        aid = str(acct["account_id"])
        if aid == "CLEARING":
            continue
        expected = int(acct["opening_paise"]) + expected_delta_iss.get(aid, 0)
        balance_discrepancy += abs(int(acct["balance_paise"]) - expected)

    for acct in data["acq_accts"]:
        aid = str(acct["account_id"])
        if aid == "CLEARING":
            continue
        expected = int(acct["opening_paise"]) + expected_delta_acq.get(aid, 0)
        balance_discrepancy += abs(int(acct["balance_paise"]) - expected)

    # Cross-ledger imbalance
    iss_clr = next(
        (int(a["balance_paise"]) for a in data["iss_accts"] if a["account_id"] == "CLEARING"),
        0,
    )
    acq_clr = next(
        (int(a["balance_paise"]) for a in data["acq_accts"] if a["account_id"] == "CLEARING"),
        0,
    )
    cross_ledger_imbalance = abs(iss_clr + acq_clr)

    # Lost accepted records: 2xx answers with no durable switch transaction row
    accepted_results = [r for r in results if r.status_code in (200, 202)]
    lost_accepted = sum(
        1 for r in accepted_results if not r.txn_id or r.txn_id not in txns_by_id
    )

    # Stranded accepted: 2xx with incomplete money effects that are neither queued
    # in outbox (PENDING) nor flagged for review.
    iss_posted_txns = {str(e["txn_id"]) for e in data["iss_entries"]}
    acq_posted_txns = {str(e["txn_id"]) for e in data["acq_entries"]}
    pending_outbox_txns = {
        str(o["txn_id"]) for o in data["outbox"] if o["status"] == "PENDING"
    }
    flagged_txns = {
        str(t["txn_id"])
        for t in data["txns"]
        if t.get("review_status") in ("UNRESOLVED_MANUAL_REVIEW", "ACKNOWLEDGED")
    }
    seen_accepted_ids = {r.txn_id for r in accepted_results if r.txn_id}
    stranded_accepted = 0
    for tid in seen_accepted_ids:
        t = txns_by_id.get(tid)
        if t is None:
            continue
        has_d = tid in iss_posted_txns
        has_c = tid in acq_posted_txns
        is_half = has_d != has_c
        incomplete_confirm = (t["state"] == "CONFIRMED" and not (has_d and has_c))
        if (is_half or incomplete_confirm) and tid not in pending_outbox_txns and tid not in flagged_txns:
            stranded_accepted += 1

    # Reconciliation stats
    discs = data["discs"]
    auto_resolved = sum(1 for d in discs if d["status"] == "AUTO_RESOLVED")
    correct_escalations = sum(
        1
        for d in discs
        if d["status"] in ("UNRESOLVED_MANUAL_REVIEW", "ACKNOWLEDGED")
    )
    recon_rate: float | None = None
    if mode == "resilient" and discs:
        recon_rate = round(auto_resolved / len(discs), 4)

    # Latencies & throughput
    accept_latencies = [r.accept_ms for r in results if r.status_code in (200, 202)]
    settle_latencies: list[float] = []
    confirmed_txns = 0
    terminal_txns = 0
    for t in data["txns"]:
        st = str(t["state"])
        if st in ("CONFIRMED", "FAILED", "REVERSED"):
            terminal_txns += 1
            try:
                dt_ms = (
                    _parse_iso(str(t["updated_at"])) - _parse_iso(str(t["created_at"]))
                ).total_seconds() * 1000.0
                if dt_ms >= 0:
                    settle_latencies.append(dt_ms)
            except Exception:  # noqa: BLE001
                pass
        if st in ("CONFIRMED", "REVERSED"):
            confirmed_txns += 1

    availability_pct = (
        round(sum(1 for r in results if r.valid_within_3s) / len(results) * 100.0, 2)
        if results
        else 100.0
    )

    invariants_ok = False
    if mode == "resilient":
        inv = verify_all(
            switch_db=switch_db,
            issuer_db=issuer_db,
            acquirer_db=acquirer_db,
            allow_in_flight=allow_in_flight_i4,
        )
        invariants_ok = bool(inv["ok"])
    else:
        # Check naive invariants strictly for honest comparison.
        invariants_ok = (
            duplicate_debits == 0
            and duplicate_credits == 0
            and balance_discrepancy == 0
            and cross_ledger_imbalance == 0
            and lost_accepted == 0
            and stranded_accepted == 0
        )

    return {
        "scenario": scenario,
        "mode": mode,
        "seed": seed,
        "requests_sent": len(results),
        "logical_requests": len(outcomes),
        "total_txns": len(data["txns"]),
        "confirmed_txns": confirmed_txns,
        "terminal_txns": terminal_txns,
        "pending_count": pending_count,
        "duplicate_debits": duplicate_debits,
        "duplicate_credits": duplicate_credits,
        "balance_discrepancy_paise": balance_discrepancy,
        "cross_ledger_imbalance_paise": cross_ledger_imbalance,
        "lost_accepted_records": lost_accepted,
        "stranded_accepted": stranded_accepted,
        "reconciliation_success_rate": recon_rate,
        "correct_escalations": correct_escalations,
        "convergence_time_ms": round(convergence_time_ms, 2)
        if convergence_time_ms is not None
        else None,
        "accept_p50_ms": percentile(accept_latencies, 50),
        "accept_p95_ms": percentile(accept_latencies, 95),
        "settle_p50_ms": percentile(settle_latencies, 50),
        "settle_p95_ms": percentile(settle_latencies, 95),
        "throughput_tps": round(terminal_txns / wall_seconds, 2),
        "confirmed_tps": round(confirmed_txns / wall_seconds, 2),
        "availability_pct": availability_pct,
        "recovery_health_ms": round(recovery_health_ms, 2)
        if recovery_health_ms is not None
        else None,
        "recovery_backlog_ms": round(recovery_backlog_ms, 2)
        if recovery_backlog_ms is not None
        else None,
        "invariants_ok": invariants_ok,
        "notes": notes,
    }
