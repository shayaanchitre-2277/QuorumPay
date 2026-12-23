"""Phase 2 tests: switch schema triggers, idempotency, lifecycle, outbox, e2e."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from common.audit import verify_chain
from common.db import connect, write_tx
from services.bank.app import create_app as create_bank_app
from services.switch import lifecycle
from services.switch.app import create_app as create_switch_app
from services.switch.dispatcher import SwitchDispatcher


def _make_bank_router_transport(
    issuer_app: Any,
    acquirer_app: Any,
    *,
    recorded_headers: list[tuple[str, dict[str, str]]] | None = None,
) -> httpx.AsyncBaseTransport:
    """Route http://issuer:8002 and http://acquirer:8003 in-process via ASGI."""
    issuer_transport = httpx.ASGITransport(app=issuer_app)
    acquirer_transport = httpx.ASGITransport(app=acquirer_app)

    class RouterTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if recorded_headers is not None:
                recorded_headers.append((str(request.url), dict(request.headers)))
            host = request.url.host
            path = request.url.path
            # Also support proxy-style /to/{target}/... paths for header/routing tests.
            if path.startswith("/to/issuer/"):
                rewritten_url = request.url.copy_with(
                    host="issuer", port=8002, path=path[len("/to/issuer") :]
                )
                req = httpx.Request(
                    request.method, rewritten_url, headers=request.headers, content=request.content
                )
                return await issuer_transport.handle_async_request(req)
            if path.startswith("/to/acquirer/"):
                rewritten_url = request.url.copy_with(
                    host="acquirer", port=8003, path=path[len("/to/acquirer") :]
                )
                req = httpx.Request(
                    request.method, rewritten_url, headers=request.headers, content=request.content
                )
                return await acquirer_transport.handle_async_request(req)
            if host == "issuer":
                return await issuer_transport.handle_async_request(request)
            if host == "acquirer":
                return await acquirer_transport.handle_async_request(request)
            raise httpx.ConnectError(f"Unknown host: {host}", request=request)

    return RouterTransport()


def _seed_banks(issuer_app: Any, acquirer_app: Any, cust_opening: int = 100_000) -> None:
    with TestClient(issuer_app) as c:
        r = c.post(
            "/_admin/seed",
            json={
                "accounts": [
                    {
                        "account_id": "cust-01",
                        "type": "CUSTOMER",
                        "opening_paise": cust_opening,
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
        )
        assert r.status_code == 200
    with TestClient(acquirer_app) as c:
        r = c.post(
            "/_admin/seed",
            json={
                "accounts": [
                    {
                        "account_id": "merch-01",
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
        )
        assert r.status_code == 200


def _insert_raw_txn(
    conn: sqlite3.Connection,
    *,
    state: str,
    decision: str | None = None,
    debit_ack: int = 0,
    credit_ack: int = 0,
    sent_any: int = 0,
) -> str:
    txn_id = str(uuid.uuid4())
    now = "2026-12-23T00:00:00Z"
    conn.execute(
        """
        INSERT INTO transactions(
          txn_id, kind, original_txn_id, client_id, client_ref,
          debit_node, debit_account, credit_node, credit_account,
          amount_paise, state, decision, debit_vote, credit_vote,
          debit_ack, credit_ack, sent_any, review_status, fail_reason,
          version, deadline_at, created_at, updated_at
        )
        VALUES (?, 'PAYMENT', NULL, 'c1', NULL,
                'issuer', 'cust-01', 'acquirer', 'merch-01',
                1000, ?, ?, NULL, NULL,
                ?, ?, ?, 'NONE', NULL,
                0, ?, ?, ?)
        """,
        (txn_id, state, decision, debit_ack, credit_ack, sent_any, now, now, now),
    )
    return txn_id


def test_illegal_state_transitions_and_check_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "switch.db"
    conn = connect(db_path)
    try:
        lifecycle.init_switch_db(conn)
        states = ("INITIATED", "PENDING", "CONFIRMED", "FAILED", "REVERSED")
        allowed = {
            ("INITIATED", "PENDING"),
            ("INITIATED", "FAILED"),
            ("PENDING", "CONFIRMED"),
            ("PENDING", "FAILED"),
            ("CONFIRMED", "REVERSED"),
        }

        for old_state in states:
            for new_state in states:
                if old_state == new_state:
                    continue
                if old_state == "INITIATED":
                    txn_id = _insert_raw_txn(conn, state="INITIATED")
                elif old_state == "PENDING":
                    txn_id = _insert_raw_txn(
                        conn, state="PENDING", decision="COMMIT", debit_ack=1, credit_ack=1, sent_any=1
                    )
                elif old_state == "CONFIRMED":
                    txn_id = _insert_raw_txn(
                        conn, state="CONFIRMED", decision="COMMIT", debit_ack=1, credit_ack=1, sent_any=1
                    )
                elif old_state == "FAILED":
                    txn_id = _insert_raw_txn(
                        conn, state="FAILED", decision="ABORT", debit_ack=1, credit_ack=1, sent_any=1
                    )
                else:
                    txn_id = _insert_raw_txn(
                        conn, state="REVERSED", decision="COMMIT", debit_ack=1, credit_ack=1, sent_any=1
                    )

                if (old_state, new_state) not in allowed:
                    # Code-level guard rejects
                    with pytest.raises(lifecycle.IllegalTransitionError):
                        lifecycle._check_legal_transition(old_state, new_state)
                    # DB trigger rejects
                    with pytest.raises(sqlite3.IntegrityError, match="illegal state transition"):
                        conn.execute(
                            "UPDATE transactions SET state = ? WHERE txn_id = ?",
                            (new_state, txn_id),
                        )

        # CHECK constraint: CONFIRMED requires decision='COMMIT' AND both acks
        with pytest.raises(sqlite3.IntegrityError):
            _insert_raw_txn(
                conn, state="CONFIRMED", decision="COMMIT", debit_ack=1, credit_ack=0, sent_any=1
            )

        # CHECK constraint: FAILED with sent_any=1 requires both acks
        with pytest.raises(sqlite3.IntegrityError):
            _insert_raw_txn(
                conn, state="FAILED", decision="ABORT", debit_ack=1, credit_ack=0, sent_any=1
            )

        # CHECK constraint: FAILED with sent_any=0 and decision='ABORT' IS allowed
        unsent_id = _insert_raw_txn(conn, state="INITIATED", sent_any=0)
        conn.execute(
            "UPDATE transactions SET state = 'FAILED', decision = 'ABORT' WHERE txn_id = ?",
            (unsent_id,),
        )
        assert conn.execute(
            "SELECT state FROM transactions WHERE txn_id = ?", (unsent_id,)
        ).fetchone()[0] == "FAILED"

        # audit_log append-only triggers
        from common.audit import append_audit

        with write_tx(conn):
            append_audit(conn, event="E1", detail={"ok": True})
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET event = 'TAMPERED'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log")
    finally:
        conn.close()


def test_decision_write_once_trigger(tmp_path: Path) -> None:
    db_path = tmp_path / "switch_dec.db"
    conn = connect(db_path)
    try:
        lifecycle.init_switch_db(conn)
        txn_id = _insert_raw_txn(conn, state="PENDING", decision=None, sent_any=1)
        conn.execute("UPDATE transactions SET decision = 'COMMIT' WHERE txn_id = ?", (txn_id,))

        with pytest.raises(sqlite3.IntegrityError, match="write-once"):
            conn.execute("UPDATE transactions SET decision = 'ABORT' WHERE txn_id = ?", (txn_id,))
        with pytest.raises(sqlite3.IntegrityError, match="write-once"):
            conn.execute("UPDATE transactions SET decision = NULL WHERE txn_id = ?", (txn_id,))
    finally:
        conn.close()


def test_idempotency_key_replay_and_mismatch_422(tmp_path: Path) -> None:
    app = create_switch_app(db_path=str(tmp_path / "switch.db"), enable_dispatcher=False)
    client = TestClient(app)

    body = {
        "debit_node": "issuer",
        "debit_account": "cust-01",
        "credit_node": "acquirer",
        "credit_account": "merch-01",
        "amount_paise": 5_000,
        "client_id": "client-A",
    }

    # Missing Idempotency-Key -> 422
    assert client.post("/payments", json=body).status_code == 422

    # First call -> 202
    r1 = client.post("/payments", json=body, headers={"Idempotency-Key": "key-1"})
    assert r1.status_code == 202
    d1 = r1.json()
    assert d1["state"] == "INITIATED"
    assert d1["settled"] is False

    # Same key + same body -> same txn_id (200)
    r2 = client.post("/payments", json=body, headers={"Idempotency-Key": "key-1"})
    assert r2.status_code == 200
    assert r2.json()["txn_id"] == d1["txn_id"]

    # Same key + different body -> 422
    bad_body = dict(body, amount_paise=9_999)
    r_bad = client.post("/payments", json=bad_body, headers={"Idempotency-Key": "key-1"})
    assert r_bad.status_code == 422

    # Same key under different client_id -> new txn_id
    other_body = dict(body, client_id="client-B")
    r_other = client.post("/payments", json=other_body, headers={"Idempotency-Key": "key-1"})
    assert r_other.status_code == 202
    assert r_other.json()["txn_id"] != d1["txn_id"]

    snap = client.get("/snapshot").json()
    assert len(snap["transactions"]) == 2
    assert snap["audit_chain"]["valid"] is True


def test_50_concurrent_same_key_requests_single_posting(tmp_path: Path) -> None:
    issuer_app = create_bank_app(
        db_path=str(tmp_path / "issuer.db"), node_name="issuer", node_role="ISSUER"
    )
    acquirer_app = create_bank_app(
        db_path=str(tmp_path / "acquirer.db"), node_name="acquirer", node_role="ACQUIRER"
    )
    _seed_banks(issuer_app, acquirer_app, cust_opening=100_000)

    switch_app = create_switch_app(
        db_path=str(tmp_path / "switch.db"),
        enable_dispatcher=False,
    )
    switch_client = TestClient(switch_app)

    payload = {
        "debit_node": "issuer",
        "debit_account": "cust-01",
        "credit_node": "acquirer",
        "credit_account": "merch-01",
        "amount_paise": 10_000,
        "client_id": "load-client",
        "client_ref": "ref-storm-1",
    }

    def send_one(_idx: int) -> tuple[int, str]:
        resp = switch_client.post(
            "/payments", json=payload, headers={"Idempotency-Key": "storm-key-1"}
        )
        return resp.status_code, resp.json()["txn_id"]

    with ThreadPoolExecutor(max_workers=25) as pool:
        results = list(pool.map(send_one, range(50)))

    txn_ids = {tid for _, tid in results}
    statuses = [code for code, _ in results]
    assert len(txn_ids) == 1
    assert statuses.count(202) == 1
    assert statuses.count(200) == 49
    txn_id = next(iter(txn_ids))

    # Now drive the outbox against the real bank apps.
    transport = _make_bank_router_transport(issuer_app, acquirer_app)

    async def drive() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            dispatcher = SwitchDispatcher(switch_app.state.get_conn, http_client=client)
            for _ in range(5):
                sent = await dispatcher.dispatch_once(client)
                if sent == 0:
                    break

    asyncio.run(drive())

    final = switch_client.get(f"/payments/{txn_id}").json()
    assert final["state"] == "CONFIRMED"
    assert final["settled"] is True
    assert len(switch_client.get("/payments").json()) == 1

    with TestClient(issuer_app) as ic, TestClient(acquirer_app) as ac:
        iss_ledger = ic.get("/ledger").json()
        acq_ledger = ac.get("/ledger").json()
        assert len(iss_ledger) == 2  # 1 debit + 1 CLEARING contra
        assert len(acq_ledger) == 2  # 1 credit + 1 CLEARING contra
        assert sum(e["amount_paise"] for e in iss_ledger) == 0
        assert sum(e["amount_paise"] for e in acq_ledger) == 0


def test_end_to_end_no_premature_settlement(tmp_path: Path) -> None:
    """Verify settled is False while PENDING (even with decision='COMMIT' & 1 ack)."""
    issuer_app = create_bank_app(
        db_path=str(tmp_path / "issuer.db"), node_name="issuer", node_role="ISSUER"
    )
    acquirer_app = create_bank_app(
        db_path=str(tmp_path / "acquirer.db"), node_name="acquirer", node_role="ACQUIRER"
    )
    _seed_banks(issuer_app, acquirer_app, cust_opening=50_000)

    switch_app = create_switch_app(
        db_path=str(tmp_path / "switch.db"),
        enable_dispatcher=False,
    )
    sc = TestClient(switch_app)
    r = sc.post(
        "/payments",
        json={
            "debit_node": "issuer",
            "debit_account": "cust-01",
            "credit_node": "acquirer",
            "credit_account": "merch-01",
            "amount_paise": 12_000,
            "client_id": "c1",
            "client_ref": "e2e-step",
        },
        headers={"Idempotency-Key": "e2e-key-1"},
    )
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]
    assert r.json()["state"] == "INITIATED"
    assert r.json()["settled"] is False

    transport = _make_bank_router_transport(issuer_app, acquirer_app)

    async def step_one(client: httpx.AsyncClient, dispatcher: SwitchDispatcher) -> None:
        conn = switch_app.state.get_conn()
        rows = lifecycle.list_pending_outbox(conn, limit=1)
        assert len(rows) == 1
        await dispatcher._send_row(client, conn, rows[0])

    async def run_steps() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            dispatcher = SwitchDispatcher(switch_app.state.get_conn, http_client=client)

            # 1) Send debit prepare
            await step_one(client, dispatcher)
            s1 = sc.get(f"/payments/{txn_id}").json()
            assert s1["state"] == "PENDING"
            assert s1["decision"] is None
            assert s1["settled"] is False

            # 2) Send credit prepare -> decision becomes COMMIT, BOTH acks still 0
            await step_one(client, dispatcher)
            s2 = sc.get(f"/payments/{txn_id}").json()
            assert s2["state"] == "PENDING"
            assert s2["decision"] == "COMMIT"
            assert s2["settled"] is False

            # 3) Send debit commit -> debit_ack=1, credit_ack=0 -> STILL NOT SETTLED
            await step_one(client, dispatcher)
            s3 = sc.get(f"/payments/{txn_id}").json()
            assert s3["state"] == "PENDING"
            assert s3["decision"] == "COMMIT"
            assert s3["settled"] is False

            # 4) Send credit commit -> BOTH acks=1 -> CONFIRMED & SETTLED
            await step_one(client, dispatcher)
            s4 = sc.get(f"/payments/{txn_id}").json()
            assert s4["state"] == "CONFIRMED"
            assert s4["decision"] == "COMMIT"
            assert s4["settled"] is True

    asyncio.run(run_steps())

    with TestClient(issuer_app) as ic, TestClient(acquirer_app) as ac:
        iss_snap = ic.get("/snapshot").json()
        acq_snap = ac.get("/snapshot").json()
        assert iss_snap["audit_chain"]["valid"] is True
        assert acq_snap["audit_chain"]["valid"] is True
        iss_clr = next(a for a in iss_snap["accounts"] if a["account_id"] == "CLEARING")
        acq_clr = next(a for a in acq_snap["accounts"] if a["account_id"] == "CLEARING")
        assert iss_clr["balance_paise"] + acq_clr["balance_paise"] == 0

    assert sc.get("/snapshot").json()["audit_chain"]["valid"] is True


def test_insufficient_funds_transitions_to_failed_zero_net_change(tmp_path: Path) -> None:
    issuer_app = create_bank_app(
        db_path=str(tmp_path / "issuer.db"), node_name="issuer", node_role="ISSUER"
    )
    acquirer_app = create_bank_app(
        db_path=str(tmp_path / "acquirer.db"), node_name="acquirer", node_role="ACQUIRER"
    )
    _seed_banks(issuer_app, acquirer_app, cust_opening=10_000)

    switch_app = create_switch_app(
        db_path=str(tmp_path / "switch.db"),
        enable_dispatcher=False,
    )
    sc = TestClient(switch_app)
    r = sc.post(
        "/payments",
        json={
            "debit_node": "issuer",
            "debit_account": "cust-01",
            "credit_node": "acquirer",
            "credit_account": "merch-01",
            "amount_paise": 50_000,
            "client_id": "c1",
        },
        headers={"Idempotency-Key": "low-funds-1"},
    )
    txn_id = r.json()["txn_id"]

    transport = _make_bank_router_transport(issuer_app, acquirer_app)

    async def drive() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            dispatcher = SwitchDispatcher(switch_app.state.get_conn, http_client=client)
            for _ in range(5):
                if await dispatcher.dispatch_once(client) == 0:
                    break

    asyncio.run(drive())

    final = sc.get(f"/payments/{txn_id}").json()
    assert final["state"] == "FAILED"
    assert final["decision"] == "ABORT"
    assert final["settled"] is False
    assert final["fail_reason"] == "insufficient_funds"

    snap = sc.get("/snapshot").json()
    # Credit prepare was cancelled when debit was rejected.
    credit_prep = next(
        o for o in snap["outbox"] if o["target"] == "acquirer" and o["verb"] == "prepare"
    )
    assert credit_prep["status"] == "CANCELLED"

    with TestClient(issuer_app) as ic, TestClient(acquirer_app) as ac:
        cust = next(a for a in ic.get("/accounts").json() if a["account_id"] == "cust-01")
        merch = next(a for a in ac.get("/accounts").json() if a["account_id"] == "merch-01")
        assert cust["balance_paise"] == 10_000 and cust["held_paise"] == 0
        assert merch["balance_paise"] == 0 and merch["held_paise"] == 0
        assert ic.get("/ledger").json() == []
        assert ac.get("/ledger").json() == []


def test_deadline_sweep_proxy_headers_and_409_review(tmp_path: Path) -> None:
    issuer_app = create_bank_app(
        db_path=str(tmp_path / "issuer.db"), node_name="issuer", node_role="ISSUER"
    )
    acquirer_app = create_bank_app(
        db_path=str(tmp_path / "acquirer.db"), node_name="acquirer", node_role="ACQUIRER"
    )
    _seed_banks(issuer_app, acquirer_app, cust_opening=50_000)

    switch_app = create_switch_app(
        db_path=str(tmp_path / "switch.db"),
        enable_dispatcher=False,
        deadline_seconds=0.0,
    )
    sc = TestClient(switch_app)

    # 1) Deadline expires before any message sent -> FAILED cleanly (sent_any=0)
    r_exp = sc.post(
        "/payments",
        json={
            "debit_node": "issuer",
            "debit_account": "cust-01",
            "credit_node": "acquirer",
            "credit_account": "merch-01",
            "amount_paise": 1_000,
            "client_id": "c1",
        },
        headers={"Idempotency-Key": "exp-1"},
    )
    exp_id = r_exp.json()["txn_id"]
    aborted = lifecycle.sweep_expired_deadlines(switch_app.state.get_conn())
    assert exp_id in aborted
    exp_final = sc.get(f"/payments/{exp_id}").json()
    assert exp_final["state"] == "FAILED"
    assert exp_final["decision"] == "ABORT"

    # 2) Proxy routing URL + X-Source / X-Client-Ref / X-Attempt headers
    switch_app2 = create_switch_app(
        db_path=str(tmp_path / "switch2.db"),
        enable_dispatcher=False,
    )
    sc2 = TestClient(switch_app2)
    r2 = sc2.post(
        "/payments",
        json={
            "debit_node": "issuer",
            "debit_account": "cust-01",
            "credit_node": "acquirer",
            "credit_account": "merch-01",
            "amount_paise": 1_000,
            "client_id": "c1",
            "client_ref": "proxy-ref-42",
        },
        headers={"Idempotency-Key": "proxy-key-1"},
    )
    txn_id2 = r2.json()["txn_id"]
    headers_seen: list[tuple[str, dict[str, str]]] = []
    transport = _make_bank_router_transport(
        issuer_app, acquirer_app, recorded_headers=headers_seen
    )

    async def drive_proxy() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            dispatcher = SwitchDispatcher(
                switch_app2.state.get_conn,
                proxy_base_url="http://chaos:8100",
                http_client=client,
            )
            for _ in range(5):
                if await dispatcher.dispatch_once(client) == 0:
                    break

    asyncio.run(drive_proxy())
    assert sc2.get(f"/payments/{txn_id2}").json()["state"] == "CONFIRMED"
    assert any("/to/issuer/internal/prepare" in url for url, _ in headers_seen)
    assert all(hdrs.get("x-source") == "switch" for _, hdrs in headers_seen)
    assert all(hdrs.get("x-client-ref") == "proxy-ref-42" for _, hdrs in headers_seen)
    assert all(hdrs.get("x-attempt") == "1" for _, hdrs in headers_seen)

    # 3) Bank 409 conflict parks outbox row and sets UNRESOLVED_MANUAL_REVIEW
    conn2 = switch_app2.state.get_conn()
    r3 = sc2.post(
        "/payments",
        json={
            "debit_node": "issuer",
            "debit_account": "cust-01",
            "credit_node": "acquirer",
            "credit_account": "merch-01",
            "amount_paise": 1_000,
            "client_id": "c1",
        },
        headers={"Idempotency-Key": "conflict-key-1"},
    )
    txn_id3 = r3.json()["txn_id"]
    lifecycle.mark_dispatched(conn2, txn_id3)
    outbox_id = conn2.execute(
        "SELECT id FROM outbox WHERE txn_id = ? LIMIT 1", (txn_id3,)
    ).fetchone()[0]
    lifecycle.record_conflict(
        conn2,
        txn_id=txn_id3,
        verb="commit",
        side="DEBIT",
        detail="HTTP 409: op_aborted",
        outbox_id=outbox_id,
    )
    assert sc2.get(f"/payments/{txn_id3}").json()["review_status"] == "UNRESOLVED_MANUAL_REVIEW"
    ob_status = conn2.execute(
        "SELECT status FROM outbox WHERE id = ?", (outbox_id,)
    ).fetchone()[0]
    assert ob_status == "PARKED"
    valid, _, _, _, err = verify_chain(conn2)
    assert valid is True and err is None
