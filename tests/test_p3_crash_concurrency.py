"""Phase 3 live integration tests: real os._exit(137) crashes, restarts, concurrency, I1-I5."""

from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from scripts.seed import build_acquirer_seed, build_issuer_seed
from scripts.verify_invariants import open_readonly, verify_all

SWITCH_URL = os.environ.get("SWITCH_URL", "http://switch:8001").rstrip("/")
ISSUER_URL = os.environ.get("ISSUER_URL", "http://issuer:8002").rstrip("/")
ACQUIRER_URL = os.environ.get("ACQUIRER_URL", "http://acquirer:8003").rstrip("/")
SWITCH_CTRL = os.environ.get("SWITCH_CONTROL_URL", "http://switch:9001").rstrip("/")
ISSUER_CTRL = os.environ.get("ISSUER_CONTROL_URL", "http://issuer:9002").rstrip("/")
ACQUIRER_CTRL = os.environ.get("ACQUIRER_CONTROL_URL", "http://acquirer:9003").rstrip("/")

SWITCH_DB = os.environ.get("SWITCH_DB_PATH", "/data/switch/switch.db")
ISSUER_DB = os.environ.get("ISSUER_DB_PATH", "/data/issuer/issuer.db")
ACQUIRER_DB = os.environ.get("ACQUIRER_DB_PATH", "/data/acquirer/acquirer.db")


def _ensure_all_nodes_up(timeout: float = 20.0) -> None:
    for ctrl in (SWITCH_CTRL, ISSUER_CTRL, ACQUIRER_CTRL):
        st = httpx.get(f"{ctrl}/status", timeout=5.0).json()
        if not st["running"]:
            r = httpx.post(f"{ctrl}/start", timeout=15.0)
            assert r.status_code == 200 and r.json()["running"] is True
    deadline = time.monotonic() + timeout
    for url in (SWITCH_URL, ISSUER_URL, ACQUIRER_URL):
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/health", timeout=2.0).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        else:
            raise AssertionError(f"Node {url} did not become healthy")


def _wait_ctrl_stopped(ctrl_url: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = httpx.get(f"{ctrl_url}/status", timeout=3.0).json()
        if st["running"] is False:
            return st
        time.sleep(0.1)
    raise AssertionError(f"Expected {ctrl_url}/status to report running=False within {timeout}s")


def _wait_txn_state(txn_id: str, target_state: str, timeout: float = 25.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=3.0)
        if r.status_code == 200:
            last = r.json()
            if last["state"] == target_state:
                return last
        time.sleep(0.15)
    raise AssertionError(f"txn {txn_id} did not reach {target_state}; last={last}")


def _seed_custom_pair(cust_id: str, merch_id: str, opening_paise: int = 50_000) -> None:
    ri = httpx.post(
        f"{ISSUER_URL}/_admin/seed",
        json={
            "accounts": [
                {
                    "account_id": cust_id,
                    "type": "CUSTOMER",
                    "opening_paise": opening_paise,
                    "status": "ACTIVE",
                },
                {
                    "account_id": "CLEARING",
                    "type": "CLEARING",
                    "opening_paise": 0,
                    "status": "ACTIVE",
                },
            ]
        },
        timeout=10.0,
    )
    assert ri.status_code == 200
    ra = httpx.post(
        f"{ACQUIRER_URL}/_admin/seed",
        json={
            "accounts": [
                {
                    "account_id": merch_id,
                    "type": "MERCHANT",
                    "opening_paise": 0,
                    "status": "ACTIVE",
                },
                {
                    "account_id": "CLEARING",
                    "type": "CLEARING",
                    "opening_paise": 0,
                    "status": "ACTIVE",
                },
            ]
        },
        timeout=10.0,
    )
    assert ra.status_code == 200


def test_s5_issuer_crash_after_debit_commit_before_reply() -> None:
    """S5: issuer dies via os._exit(137) after durable debit commit, before HTTP reply."""
    _ensure_all_nodes_up()
    suffix = uuid.uuid4().hex[:8]
    cust_id = f"p3-s5-c-{suffix}"
    merch_id = f"p3-s5-m-{suffix}"
    _seed_custom_pair(cust_id, merch_id, opening_paise=50_000)

    status_before = httpx.get(f"{ISSUER_CTRL}/status", timeout=5.0).json()
    old_pid = status_before["pid"]

    # Arm crash point on issuer
    arm = httpx.post(
        f"{ISSUER_URL}/_chaos/crashpoint",
        json={"point": "after_commit_before_reply"},
        timeout=5.0,
    )
    assert arm.status_code == 200

    # Submit payment
    idem = f"p3-s5-{suffix}"
    resp = httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": 10_000,
            "client_id": "p3-test",
            "client_ref": idem,
        },
        headers={"Idempotency-Key": idem},
        timeout=10.0,
    )
    assert resp.status_code == 202
    txn_id = resp.json()["txn_id"]

    # Assert issuer child process actually died while supervisor stayed alive
    stopped = _wait_ctrl_stopped(ISSUER_CTRL, timeout=15.0)
    assert stopped["running"] is False
    assert stopped["last_exit_code"] == 137

    # While issuer is down, the payment MUST NOT be marked settled
    mid = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0).json()
    assert mid["settled"] is False

    # Restart issuer via supervisor control port
    restart = httpx.post(f"{ISSUER_CTRL}/start", timeout=15.0).json()
    assert restart["running"] is True
    assert restart["healthy"] is True
    assert restart["pid"] != old_pid

    # Switch outbox retry completes the payment idempotently
    final = _wait_txn_state(txn_id, "CONFIRMED", timeout=25.0)
    assert final["settled"] is True
    assert final["decision"] == "COMMIT"

    # Debit posted EXACTLY ONCE on issuer ledger (1 customer + 1 CLEARING contra row)
    issuer_ledger = httpx.get(f"{ISSUER_URL}/ledger", timeout=5.0).json()
    rows_for_txn = [e for e in issuer_ledger if e["txn_id"] == txn_id]
    assert len(rows_for_txn) == 2
    assert sum(e["amount_paise"] for e in rows_for_txn) == 0

    report = verify_all(
        switch_db=SWITCH_DB, issuer_db=ISSUER_DB, acquirer_db=ACQUIRER_DB
    )
    assert report["ok"] is True, report


def test_switch_crash_after_decision_before_dispatch() -> None:
    """Switch dies via os._exit(137) after committing decision='COMMIT', before dispatch."""
    _ensure_all_nodes_up()
    suffix = uuid.uuid4().hex[:8]
    cust_id = f"p3-sw-c-{suffix}"
    merch_id = f"p3-sw-m-{suffix}"
    _seed_custom_pair(cust_id, merch_id, opening_paise=50_000)

    status_before = httpx.get(f"{SWITCH_CTRL}/status", timeout=5.0).json()
    old_pid = status_before["pid"]

    # Arm crash point on switch
    arm = httpx.post(
        f"{SWITCH_URL}/_chaos/crashpoint",
        json={"point": "after_decision_before_dispatch"},
        timeout=5.0,
    )
    assert arm.status_code == 200

    # Submit payment
    idem = f"p3-sw-{suffix}"
    resp = httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": 7_500,
            "client_id": "p3-test",
            "client_ref": idem,
        },
        headers={"Idempotency-Key": idem},
        timeout=10.0,
    )
    assert resp.status_code == 202
    txn_id = resp.json()["txn_id"]

    # Assert switch child process died while supervisor stayed alive
    stopped = _wait_ctrl_stopped(SWITCH_CTRL, timeout=15.0)
    assert stopped["running"] is False
    assert stopped["last_exit_code"] == 137

    # Inspect switch.db directly while switch is down: durable decision & pending commits!
    s_conn = open_readonly(SWITCH_DB)
    try:
        row = s_conn.execute(
            "SELECT state, decision, debit_ack, credit_ack FROM transactions WHERE txn_id = ?",
            (txn_id,),
        ).fetchone()
        assert row is not None
        assert row["state"] == "PENDING"
        assert row["decision"] == "COMMIT"
        assert row["debit_ack"] == 0 and row["credit_ack"] == 0
        pending_commits = s_conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE txn_id = ? AND verb = 'commit' AND status = 'PENDING'",
            (txn_id,),
        ).fetchone()[0]
        assert pending_commits == 2
    finally:
        s_conn.close()

    # Restart switch via supervisor control port
    restart = httpx.post(f"{SWITCH_CTRL}/start", timeout=15.0).json()
    assert restart["running"] is True
    assert restart["healthy"] is True
    assert restart["pid"] != old_pid

    # Switch resumes from durable outbox and drives payment to CONFIRMED
    final = _wait_txn_state(txn_id, "CONFIRMED", timeout=25.0)
    assert final["settled"] is True
    assert final["decision"] == "COMMIT"

    report = verify_all(
        switch_db=SWITCH_DB, issuer_db=ISSUER_DB, acquirer_db=ACQUIRER_DB
    )
    assert report["ok"] is True, report


def test_50_concurrent_payments_live_stack_invariants() -> None:
    """Fire 50 concurrent payments against live switch/issuer/acquirer and verify I1-I5."""
    _ensure_all_nodes_up()
    assert (
        httpx.post(
            f"{ISSUER_URL}/_admin/seed",
            json={"accounts": build_issuer_seed()},
            timeout=10.0,
        ).status_code
        == 200
    )
    assert (
        httpx.post(
            f"{ACQUIRER_URL}/_admin/seed",
            json={"accounts": build_acquirer_seed()},
            timeout=10.0,
        ).status_code
        == 200
    )

    run_tag = uuid.uuid4().hex[:8]

    def submit_one(idx: int) -> str:
        cust = f"cust-{(idx % 20) + 1:02d}"
        merch = f"merch-{(idx % 5) + 1:02d}"
        idem = f"p3-conc-{run_tag}-{idx:03d}"
        r = httpx.post(
            f"{SWITCH_URL}/payments",
            json={
                "debit_node": "issuer",
                "debit_account": cust,
                "credit_node": "acquirer",
                "credit_account": merch,
                "amount_paise": 1_000,
                "client_id": "p3-conc",
                "client_ref": idem,
            },
            headers={"Idempotency-Key": idem},
            timeout=10.0,
        )
        assert r.status_code == 202, r.text
        return r.json()["txn_id"]

    with ThreadPoolExecutor(max_workers=20) as pool:
        txn_ids = list(pool.map(submit_one, range(50)))

    assert len(set(txn_ids)) == 50

    deadline = time.monotonic() + 45.0
    remaining = set(txn_ids)
    while remaining and time.monotonic() < deadline:
        done_now = set()
        for tid in remaining:
            st = httpx.get(f"{SWITCH_URL}/payments/{tid}", timeout=5.0).json()
            if st["state"] == "CONFIRMED":
                assert st["settled"] is True
                done_now.add(tid)
            elif st["state"] == "FAILED":
                raise AssertionError(f"Unexpected FAILED payment {tid}: {st}")
        remaining -= done_now
        if remaining:
            time.sleep(0.25)

    assert not remaining, f"Payments did not settle in time: {sorted(remaining)[:5]}"

    report = verify_all(
        switch_db=SWITCH_DB, issuer_db=ISSUER_DB, acquirer_db=ACQUIRER_DB
    )
    assert report["ok"] is True, report
