"""Phase 5 tests: pure classify.py table, partition+parked recovery, reversal, S6."""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Callable

import httpx

from scripts.verify_invariants import verify_all
from services.reconciler.classify import classify_transaction
from tests.conftest import (
    ACQUIRER_DB,
    ACQUIRER_URL,
    ISSUER_DB,
    ISSUER_URL,
    SWITCH_DB,
    SWITCH_URL,
    wait_for_txn_state,
)

RECON_URL = os.environ.get("RECONCILER_URL", "http://reconciler:8004").rstrip("/")


def _sw(
    *,
    state: str = "PENDING",
    decision: str | None = "COMMIT",
    debit_ack: int = 0,
    credit_ack: int = 0,
    amount_paise: int = 10_000,
    deadline_at: str = "2026-12-23T00:00:00Z",
    updated_at: str = "2026-12-23T00:00:00Z",
) -> dict[str, Any]:
    return {
        "txn_id": "t1",
        "state": state,
        "decision": decision,
        "debit_node": "issuer",
        "debit_account": "cust-01",
        "credit_node": "acquirer",
        "credit_account": "merch-01",
        "amount_paise": amount_paise,
        "debit_ack": debit_ack,
        "credit_ack": credit_ack,
        "deadline_at": deadline_at,
        "updated_at": updated_at,
    }


def _op(
    side: str,
    status: str,
    *,
    account_id: str | None = None,
    amount_paise: int = 10_000,
    request_hash: str = "a" * 64,
) -> dict[str, Any]:
    return {
        "txn_id": "t1",
        "side": side,
        "account_id": account_id or ("cust-01" if side == "DEBIT" else "merch-01"),
        "amount_paise": amount_paise,
        "request_hash": request_hash,
        "status": status,
    }


def _pair(side: str, account_id: str, amount_paise: int = 10_000) -> list[dict[str, Any]]:
    delta = -amount_paise if side == "DEBIT" else amount_paise
    return [
        {"txn_id": "t1", "account_id": account_id, "amount_paise": delta},
        {"txn_id": "t1", "account_id": "CLEARING", "amount_paise": -delta},
    ]


def test_classify_every_decision_table_row() -> None:
    now = "2026-12-23T00:01:00Z"

    # Row 1: COMMIT + both COMMITTED (unacked) -> RECORD_ACKS_CONFIRM
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="COMMIT", debit_ack=1, credit_ack=0),
        debit_op=_op("DEBIT", "COMMITTED"),
        credit_op=_op("CREDIT", "COMMITTED"),
        debit_entries=_pair("DEBIT", "cust-01"),
        credit_entries=_pair("CREDIT", "merch-01"),
        now_iso=now,
    )
    assert r is not None and r["action"] == "RECORD_ACKS_CONFIRM"

    # Row 2: COMMIT + either PREPARED -> REDRIVE_COMMIT
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="COMMIT"),
        debit_op=_op("DEBIT", "COMMITTED"),
        credit_op=_op("CREDIT", "PREPARED"),
        debit_entries=_pair("DEBIT", "cust-01"),
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "REDRIVE_COMMIT"

    # Row 3: COMMIT + ABORTED / REJECTED / missing -> ESCALATE_REVIEW
    for bad_status in ("ABORTED", "REJECTED", None):
        r = classify_transaction(
            txn_id="t1",
            switch_txn=_sw(state="PENDING", decision="COMMIT"),
            debit_op=_op("DEBIT", bad_status) if bad_status else None,
            credit_op=_op("CREDIT", "COMMITTED"),
            debit_entries=[],
            credit_entries=_pair("CREDIT", "merch-01"),
            now_iso=now,
        )
        assert r is not None and r["action"] == "ESCALATE_REVIEW"
        assert r["category"] == "SPLIT_OUTCOME"

    # Row 4: ABORT + neither COMMITTED -> REDRIVE_ABORT
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="ABORT", debit_ack=1, credit_ack=0),
        debit_op=_op("DEBIT", "ABORTED"),
        credit_op=_op("CREDIT", "PREPARED"),
        debit_entries=[],
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "REDRIVE_ABORT"

    # Row 5: ABORT + either COMMITTED -> ESCALATE_REVIEW
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="ABORT"),
        debit_op=_op("DEBIT", "COMMITTED"),
        credit_op=_op("CREDIT", "ABORTED"),
        debit_entries=_pair("DEBIT", "cust-01"),
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "COMMITTED_ON_ABORT"

    # Row 6: decision=None + past deadline + neither COMMITTED -> DECIDE_ABORT
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision=None, deadline_at="2026-12-23T00:00:30Z"),
        debit_op=_op("DEBIT", "PREPARED"),
        credit_op=None,
        debit_entries=[],
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "DECIDE_ABORT"

    # Row 7: decision=None + either COMMITTED -> ESCALATE_REVIEW
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision=None, deadline_at="2026-12-23T00:05:00Z"),
        debit_op=_op("DEBIT", "COMMITTED"),
        credit_op=None,
        debit_entries=_pair("DEBIT", "cust-01"),
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "COMMITTED_WITHOUT_DECISION"

    # Row 8: No switch record + any bank record -> ORPHAN_BANK_RECORD
    r = classify_transaction(
        txn_id="t-orphan",
        switch_txn=None,
        debit_op=_op("DEBIT", "PREPARED"),
        credit_op=None,
        debit_entries=[],
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "ORPHAN_BANK_RECORD"

    # Extra row: Amount / account mismatch -> DATA_MISMATCH
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="COMMIT", amount_paise=10_000),
        debit_op=_op("DEBIT", "PREPARED", amount_paise=9_999),
        credit_op=_op("CREDIT", "PREPARED"),
        debit_entries=[],
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "DATA_MISMATCH"

    # Extra row: Ledger vs op disagreement (COMMITTED with 0 rows) -> LEDGER_OP_MISMATCH
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="PENDING", decision="COMMIT"),
        debit_op=_op("DEBIT", "COMMITTED"),
        credit_op=_op("CREDIT", "PREPARED"),
        debit_entries=[],
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "LEDGER_OP_MISMATCH"

    # Extra row: ABORTED with unexpected ledger rows -> LEDGER_OP_MISMATCH
    r = classify_transaction(
        txn_id="t1",
        switch_txn=_sw(state="FAILED", decision="ABORT", debit_ack=1, credit_ack=1),
        debit_op=_op("DEBIT", "ABORTED"),
        credit_op=_op("CREDIT", "ABORTED"),
        debit_entries=_pair("DEBIT", "cust-01"),
        credit_entries=[],
        now_iso=now,
    )
    assert r is not None and r["action"] == "ESCALATE_REVIEW"
    assert r["category"] == "LEDGER_OP_MISMATCH"

    # Clean CONFIRMED -> None
    assert (
        classify_transaction(
            txn_id="t1",
            switch_txn=_sw(state="CONFIRMED", decision="COMMIT", debit_ack=1, credit_ack=1),
            debit_op=_op("DEBIT", "COMMITTED"),
            credit_op=_op("CREDIT", "COMMITTED"),
            debit_entries=_pair("DEBIT", "cust-01"),
            credit_entries=_pair("CREDIT", "merch-01"),
            now_iso=now,
        )
        is None
    )

    # Clean FAILED with valid __TOMBSTONE__ on credit bank -> None (NOT DATA_MISMATCH!)
    assert (
        classify_transaction(
            txn_id="t1",
            switch_txn=_sw(state="FAILED", decision="ABORT", debit_ack=1, credit_ack=1),
            debit_op=_op("DEBIT", "ABORTED"),
            credit_op=_op(
                "DEBIT",
                "ABORTED",
                account_id="__TOMBSTONE__",
                amount_paise=0,
                request_hash="",
            ),
            debit_entries=[],
            credit_entries=[],
            now_iso=now,
        )
        is None
    )

    # Young non-terminal transaction within grace window -> None
    assert (
        classify_transaction(
            txn_id="t1",
            switch_txn=_sw(
                state="PENDING",
                decision="COMMIT",
                updated_at="2026-12-23T00:00:59Z",
            ),
            debit_op=_op("DEBIT", "PREPARED"),
            credit_op=_op("CREDIT", "PREPARED"),
            debit_entries=[],
            credit_entries=[],
            now_iso=now,
            grace_s=5.0,
        )
        is None
    )


def test_live_partition_parked_outbox_partial_then_converge(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """Partition switch<->acquirer until outbox parks; recon partial then heals & converges."""
    httpx.post(f"{RECON_URL}/_admin/reset", timeout=5.0).raise_for_status()
    cust_id, merch_id = make_account_pair("p5-part", opening_paise=100_000)

    r_part = httpx.post(
        f"{clean_chaos}/rules",
        json={"action": "partition", "between": ["switch", "acquirer"]},
        timeout=5.0,
    )
    r_part.raise_for_status()
    part_id = r_part.json()["id"]

    # Also partition reconciler <-> acquirer so partial recon run is exercised honestly.
    r_rpart = httpx.post(
        f"{clean_chaos}/rules",
        json={"action": "partition", "between": ["reconciler", "acquirer"]},
        timeout=5.0,
    )
    r_rpart.raise_for_status()
    rpart_id = r_rpart.json()["id"]

    idem = f"p5-part-{uuid.uuid4().hex[:8]}"
    r = httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": 18_000,
            "client_id": "p5-test",
            "client_ref": idem,
        },
        headers={"Idempotency-Key": idem},
        timeout=10.0,
    )
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]

    # Wait until deadline expires and abort outbox row to acquirer parks (~16s max).
    deadline = time.monotonic() + 25.0
    parked = False
    while time.monotonic() < deadline:
        snap = httpx.get(f"{SWITCH_URL}/snapshot", timeout=5.0).json()
        tx = next(t for t in snap["transactions"] if t["txn_id"] == txn_id)
        obs = [o for o in snap["outbox"] if o["txn_id"] == txn_id and o["status"] == "PARKED"]
        if tx["decision"] == "ABORT" and obs:
            parked = True
            break
        time.sleep(0.3)
    assert parked, "Expected switch abort outbox row to PARK while partitioned"

    # Partial recon run while partitioned refuses to resolve anything.
    partial_run = httpx.post(f"{RECON_URL}/reconcile/run?grace_s=0", timeout=15.0).json()
    assert partial_run["partial"] is True
    assert "acquirer" in partial_run["unreachable_nodes"]
    assert partial_run["auto_actions"] == 0

    # Heal both partitions and run reconciliation -> auto-repairs parked abort to FAILED!
    httpx.delete(f"{clean_chaos}/rules/{part_id}", timeout=5.0).raise_for_status()
    httpx.delete(f"{clean_chaos}/rules/{rpart_id}", timeout=5.0).raise_for_status()

    healed_run = httpx.post(f"{RECON_URL}/reconcile/run?grace_s=0", timeout=20.0).json()
    assert healed_run["partial"] is False
    assert healed_run["auto_actions"] >= 1

    final = wait_for_txn_state(txn_id, "FAILED", timeout=15.0)
    assert final["decision"] == "ABORT"
    assert final["settled"] is False

    anchors = httpx.get(f"{RECON_URL}/reconcile/anchors", timeout=5.0).json()
    assert {a["node"] for a in anchors} == {"switch", "issuer", "acquirer"}

    check_invariants()


def test_live_compensating_reversal_atomic(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """Confirm payment, reverse with swapped roles, original becomes REVERSED, 2nd rejected."""
    cust_id, merch_id = make_account_pair("p5-rev", opening_paise=100_000)

    idem = f"p5-rev-{uuid.uuid4().hex[:8]}"
    r = httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": 15_000,
            "client_id": "p5-test",
            "client_ref": idem,
        },
        headers={"Idempotency-Key": idem},
        timeout=10.0,
    )
    assert r.status_code == 202
    orig_id = r.json()["txn_id"]
    orig_confirmed = wait_for_txn_state(orig_id, "CONFIRMED", timeout=15.0)
    assert orig_confirmed["settled"] is True

    # Reverse the confirmed payment
    rev_key = f"rev-{uuid.uuid4().hex[:8]}"
    rr = httpx.post(
        f"{SWITCH_URL}/payments/{orig_id}/reverse",
        json={"client_id": "p5-test", "client_ref": rev_key},
        headers={"Idempotency-Key": rev_key},
        timeout=10.0,
    )
    assert rr.status_code == 202, rr.text
    rev = rr.json()
    assert rev["kind"] == "REVERSAL"
    assert rev["debit_node"] == "acquirer"
    assert rev["debit_account"] == merch_id
    assert rev["credit_node"] == "issuer"
    assert rev["credit_account"] == cust_id

    rev_final = wait_for_txn_state(rev["txn_id"], "CONFIRMED", timeout=15.0)
    assert rev_final["settled"] is True

    # Original payment is now atomically REVERSED
    orig_after = httpx.get(f"{SWITCH_URL}/payments/{orig_id}", timeout=5.0).json()
    assert orig_after["state"] == "REVERSED"

    # Second live reversal attempt rejected with 409
    rr2 = httpx.post(
        f"{SWITCH_URL}/payments/{orig_id}/reverse",
        json={"client_id": "p5-test"},
        headers={"Idempotency-Key": f"rev2-{uuid.uuid4().hex[:8]}"},
        timeout=10.0,
    )
    assert rr2.status_code == 409

    # Customer & merchant balances return to exact opening amounts
    cust = next(a for a in httpx.get(f"{ISSUER_URL}/accounts", timeout=5.0).json() if a["account_id"] == cust_id)
    merch = next(a for a in httpx.get(f"{ACQUIRER_URL}/accounts", timeout=5.0).json() if a["account_id"] == merch_id)
    assert cust["balance_paise"] == 100_000 and cust["held_paise"] == 0
    assert merch["balance_paise"] == 0 and merch["held_paise"] == 0

    check_invariants()


def test_s6_split_outcome_flagged_and_acknowledged(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
) -> None:
    """S6: issuer force-aborted while acquirer committed -> escalated, zero auto movement."""
    cust_id, merch_id = make_account_pair("p5-s6", opening_paise=100_000)

    # Block commit to issuer while allowing prepare + acquirer commit.
    r_rule = httpx.post(
        f"{clean_chaos}/rules",
        json={
            "action": "drop_request",
            "source": "switch",
            "target": "issuer",
            "verb": "commit",
        },
        timeout=5.0,
    )
    r_rule.raise_for_status()

    idem = f"p5-s6-{uuid.uuid4().hex[:8]}"
    r = httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": 25_000,
            "client_id": "p5-test",
            "client_ref": idem,
        },
        headers={"Idempotency-Key": idem},
        timeout=10.0,
    )
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]

    # Wait until acquirer committed and issuer is still PREPARED
    deadline = time.monotonic() + 15.0
    ready = False
    while time.monotonic() < deadline:
        iss_ops = httpx.get(f"{ISSUER_URL}/ops", timeout=5.0).json()
        acq_ops = httpx.get(f"{ACQUIRER_URL}/ops", timeout=5.0).json()
        i_op = next((o for o in iss_ops if o["txn_id"] == txn_id), None)
        a_op = next((o for o in acq_ops if o["txn_id"] == txn_id), None)
        if i_op and a_op and i_op["status"] == "PREPARED" and a_op["status"] == "COMMITTED":
            ready = True
            break
        time.sleep(0.15)
    assert ready, "Expected acquirer COMMITTED and issuer PREPARED"

    # Force-abort issuer hold (creates impossible split outcome)
    fa = httpx.post(f"{ISSUER_URL}/_chaos/force-abort/{txn_id}", timeout=5.0)
    assert fa.status_code == 200 and fa.json()["status"] == "ABORTED"

    # Clear chaos rules and run reconciliation
    httpx.post(f"{clean_chaos}/rules/clear", timeout=5.0).raise_for_status()
    run = httpx.post(f"{RECON_URL}/reconcile/run?grace_s=0", timeout=20.0).json()
    assert run["partial"] is False
    assert run["passes"] >= 2  # 2-consecutive-scan escalation filter

    discs = httpx.get(f"{RECON_URL}/reconcile/discrepancies", timeout=5.0).json()
    s6_disc = next(
        d for d in discs if d["txn_id"] == txn_id and d["category"] == "SPLIT_OUTCOME"
    )
    assert s6_disc["status"] == "UNRESOLVED_MANUAL_REVIEW"
    assert s6_disc["evidence"]["debit_op_status"] == "ABORTED"
    assert s6_disc["evidence"]["credit_op_status"] == "COMMITTED"

    sw_txn = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0).json()
    assert sw_txn["review_status"] == "UNRESOLVED_MANUAL_REVIEW"
    assert sw_txn["state"] != "CONFIRMED"

    # Zero automatic money movement: issuer balance intact & hold released; acquirer untouched
    cust = next(a for a in httpx.get(f"{ISSUER_URL}/accounts", timeout=5.0).json() if a["account_id"] == cust_id)
    merch = next(a for a in httpx.get(f"{ACQUIRER_URL}/accounts", timeout=5.0).json() if a["account_id"] == merch_id)
    assert cust["balance_paise"] == 100_000 and cust["held_paise"] == 0
    assert merch["balance_paise"] == 25_000

    # Operator acknowledges discrepancy with note (moves zero money)
    ack = httpx.post(
        f"{RECON_URL}/reconcile/discrepancies/{s6_disc['id']}/acknowledge",
        json={"note": "S6 manual review verified externally"},
        timeout=5.0,
    )
    assert ack.status_code == 200
    assert ack.json()["status"] == "ACKNOWLEDGED"
    assert ack.json()["note"] == "S6 manual review verified externally"

    sw_after = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0).json()
    assert sw_after["review_status"] == "ACKNOWLEDGED"

    # Independently confirm I1-I3 + hash chains remain valid and I4 honestly reports S6!
    report = verify_all(
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        allow_in_flight=True,
    )
    assert report["invariants"]["I1"]["ok"] is True
    assert report["invariants"]["I2"]["ok"] is True
    assert report["invariants"]["I3"]["ok"] is True
    assert report["invariants"]["I4"]["ok"] is True
    assert all(c["valid"] for c in report["invariants"]["audit_chains"].values())
    assert any(h["txn_id"] == txn_id for h in report["invariants"]["I4"]["half_committed_txns"])
