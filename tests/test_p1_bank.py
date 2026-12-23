"""Phase 1 tests: common modules, bank schema/triggers, ledger, API, concurrency, I1-I3."""

from __future__ import annotations

import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from common.audit import GENESIS_HASH, append_audit, verify_chain
from common.db import connect, write_tx
from common.hashing import canonical_json, compute_request_hash
from scripts.seed import build_acquirer_seed, build_issuer_seed, seed_sqlite_db
from services.bank import ledger
from services.bank.app import create_app


def _make_req_hash(
    *,
    amount_paise: int = 10_000,
    debit_account: str = "cust-01",
    credit_account: str = "merch-01",
    kind: str = "PAYMENT",
) -> str:
    return compute_request_hash(
        kind=kind,
        debit_node="issuer",
        debit_account=debit_account,
        credit_node="acquirer",
        credit_account=credit_account,
        amount_paise=amount_paise,
    )


def _assert_invariants_i1_i2_i3(db_path: Path) -> None:
    """Independently verify I1, I2, I3 directly from raw SQLite tables."""
    conn = connect(db_path)
    try:
        # I1: ledger entries on each node sum to zero
        total = conn.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) FROM ledger_entries"
        ).fetchone()[0]
        assert total == 0, f"I1 violated: ledger sum is {total}"

        # I2: balance == opening + sum(entries) for every account
        accounts = conn.execute("SELECT * FROM accounts").fetchall()
        for acct in accounts:
            acct_id = acct["account_id"]
            delta_sum = conn.execute(
                "SELECT COALESCE(SUM(amount_paise), 0) FROM ledger_entries WHERE account_id = ?",
                (acct_id,),
            ).fetchone()[0]
            assert (
                acct["balance_paise"] == acct["opening_paise"] + delta_sum
            ), f"I2 violated on {acct_id}"

        # I3: held == sum(PREPARED debits) and available >= 0 for non-CLEARING
        for acct in accounts:
            acct_id = acct["account_id"]
            prepared_debits = conn.execute(
                """
                SELECT COALESCE(SUM(amount_paise), 0)
                FROM ops
                WHERE account_id = ? AND side = 'DEBIT' AND status = 'PREPARED'
                """,
                (acct_id,),
            ).fetchone()[0]
            assert (
                acct["held_paise"] == prepared_debits
            ), f"I3 held mismatch on {acct_id}: {acct['held_paise']} != {prepared_debits}"
            if acct["type"] != "CLEARING":
                assert (
                    acct["balance_paise"] - acct["held_paise"] >= 0
                ), f"I3 negative available on {acct_id}"
    finally:
        conn.close()


def _make_issuer_client(tmp_path: Path, opening_paise: int = 100_000) -> tuple[TestClient, Path]:
    db_path = tmp_path / "issuer.db"
    app = create_app(db_path=str(db_path), node_name="issuer", node_role="ISSUER")
    client = TestClient(app)
    resp = client.post(
        "/_admin/seed",
        json={
            "accounts": [
                {
                    "account_id": "cust-01",
                    "type": "CUSTOMER",
                    "opening_paise": opening_paise,
                    "status": "ACTIVE",
                },
                {
                    "account_id": "cust-frozen",
                    "type": "CUSTOMER",
                    "opening_paise": opening_paise,
                    "status": "FROZEN",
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
    assert resp.status_code == 200
    return client, db_path


def _make_acquirer_client(tmp_path: Path) -> tuple[TestClient, Path]:
    db_path = tmp_path / "acquirer.db"
    app = create_app(db_path=str(db_path), node_name="acquirer", node_role="ACQUIRER")
    client = TestClient(app)
    resp = client.post("/_admin/seed", json={"accounts": build_acquirer_seed()})
    assert resp.status_code == 200
    return client, db_path


def test_sqlite_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "pragmas.db"
    conn = connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_canonical_json_and_request_hash() -> None:
    assert canonical_json({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    h1 = _make_req_hash(amount_paise=10_000)
    h2 = _make_req_hash(amount_paise=10_000)
    h3 = _make_req_hash(amount_paise=10_001)
    assert len(h1) == 64
    assert h1 == h2
    assert h1 != h3


def test_audit_chain_append_verify_and_tamper_detection(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    conn = connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE audit_log(
              seq INTEGER PRIMARY KEY AUTOINCREMENT,
              ts TEXT NOT NULL,
              txn_id TEXT,
              event TEXT NOT NULL,
              detail TEXT NOT NULL,
              prev_hash TEXT NOT NULL,
              hash TEXT NOT NULL UNIQUE
            )
            """
        )
        assert verify_chain(conn) == (True, 0, 0, GENESIS_HASH, None)

        with write_tx(conn):
            e1 = append_audit(conn, event="E1", detail={"k": 1}, txn_id="t1")
            e2 = append_audit(conn, event="E2", detail={"k": 2}, txn_id="t2")

        assert e1["prev_hash"] == GENESIS_HASH
        assert e2["prev_hash"] == e1["hash"]
        assert verify_chain(conn) == (True, 2, e2["seq"], e2["hash"], None)

        # Tamper directly on a table without triggers to verify detection
        conn.execute("UPDATE audit_log SET detail = '{\"k\":999}' WHERE seq = 1")
        valid, count, head_seq, head_hash, error = verify_chain(conn)
        assert valid is False
        assert count == 0
        assert error is not None and "hash mismatch" in error
    finally:
        conn.close()


def test_prepare_replay_and_hash_mismatch(tmp_path: Path) -> None:
    client, db_path = _make_issuer_client(tmp_path, opening_paise=10_000)
    txn_id = str(uuid.uuid4())
    req_hash = _make_req_hash(amount_paise=10_000)

    r1 = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 10_000,
            "request_hash": req_hash,
        },
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "PREPARED"
    assert r1.json()["replayed"] is False
    assert r1.json()["available_paise"] == 0

    # Replay same payload even though available balance is now 0 -> stored vote PREPARED
    r2 = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 10_000,
            "request_hash": req_hash,
        },
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "PREPARED"
    assert r2.json()["replayed"] is True
    assert r2.json()["held_paise"] == 10_000

    # Different request_hash with same txn_id -> HTTP 409
    r_bad = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 10_000,
            "request_hash": _make_req_hash(amount_paise=99_999),
        },
    )
    assert r_bad.status_code == 409

    # Commit and replay prepare -> still returns stored COMMITTED status
    rc = client.post("/internal/commit", json={"txn_id": txn_id})
    assert rc.status_code == 200
    r3 = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 10_000,
            "request_hash": req_hash,
        },
    )
    assert r3.status_code == 200
    assert r3.json()["status"] == "COMMITTED"
    assert r3.json()["replayed"] is True

    _assert_invariants_i1_i2_i3(db_path)


def test_abort_before_prepare_tombstone(tmp_path: Path) -> None:
    client, db_path = _make_issuer_client(tmp_path, opening_paise=50_000)
    txn_id = str(uuid.uuid4())
    req_hash = _make_req_hash(amount_paise=10_000)

    # Abort arrives before prepare -> creates ABORTED tombstone
    ra = client.post("/internal/abort", json={"txn_id": txn_id, "reason": "deadline"})
    assert ra.status_code == 200
    assert ra.json()["status"] == "ABORTED"
    assert ra.json()["tombstoned"] is True

    # Late prepare cannot create a hold
    rp = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 10_000,
            "request_hash": req_hash,
        },
    )
    assert rp.status_code == 200
    assert rp.json()["status"] == "ABORTED"
    assert rp.json()["replayed"] is True

    acct = next(a for a in client.get("/accounts").json() if a["account_id"] == "cust-01")
    assert acct["held_paise"] == 0
    assert acct["balance_paise"] == 50_000

    # Repeated abort on tombstone returns idempotent 200
    ra2 = client.post("/internal/abort", json={"txn_id": txn_id})
    assert ra2.status_code == 200
    assert ra2.json()["status"] == "ABORTED"
    assert ra2.json()["already_final"] is True

    # Commit on tombstoned/aborted op returns 409
    rc = client.post("/internal/commit", json={"txn_id": txn_id})
    assert rc.status_code == 409

    _assert_invariants_i1_i2_i3(db_path)


def test_commit_idempotency_and_conflicts(tmp_path: Path) -> None:
    issuer_client, issuer_db = _make_issuer_client(tmp_path, opening_paise=50_000)
    acquirer_client, acquirer_db = _make_acquirer_client(tmp_path)

    # Commit on missing op -> 409
    missing_txn = str(uuid.uuid4())
    assert issuer_client.post("/internal/commit", json={"txn_id": missing_txn}).status_code == 409

    # Happy path double-entry on both issuer (debit) and acquirer (credit)
    txn_id = str(uuid.uuid4())
    req_hash = _make_req_hash(amount_paise=12_500)
    assert issuer_client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 12_500,
            "request_hash": req_hash,
        },
    ).json()["status"] == "PREPARED"
    assert acquirer_client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "CREDIT",
            "account_id": "merch-01",
            "amount_paise": 12_500,
            "request_hash": req_hash,
        },
    ).json()["status"] == "PREPARED"

    c1 = issuer_client.post("/internal/commit", json={"txn_id": txn_id})
    c2 = issuer_client.post("/internal/commit", json={"txn_id": txn_id})
    assert c1.status_code == 200 and c1.json()["already_committed"] is False
    assert c2.status_code == 200 and c2.json()["already_committed"] is True
    assert len(issuer_client.get("/ledger").json()) == 2  # customer + CLEARING

    ac = acquirer_client.post("/internal/commit", json={"txn_id": txn_id})
    assert ac.status_code == 200 and ac.json()["status"] == "COMMITTED"
    assert len(acquirer_client.get("/ledger").json()) == 2  # merchant + CLEARING

    # Abort on already COMMITTED -> 409
    assert issuer_client.post("/internal/abort", json={"txn_id": txn_id}).status_code == 409

    # I4 check for this single settled txn: issuer CLEARING + acquirer CLEARING == 0
    iss_clr = next(a for a in issuer_client.get("/accounts").json() if a["account_id"] == "CLEARING")
    acq_clr = next(a for a in acquirer_client.get("/accounts").json() if a["account_id"] == "CLEARING")
    assert iss_clr["balance_paise"] == 12_500
    assert acq_clr["balance_paise"] == -12_500
    assert iss_clr["balance_paise"] + acq_clr["balance_paise"] == 0

    _assert_invariants_i1_i2_i3(issuer_db)
    _assert_invariants_i1_i2_i3(acquirer_db)


def test_insufficient_funds_inactive_missing_and_abort_idempotency(tmp_path: Path) -> None:
    client, db_path = _make_issuer_client(tmp_path, opening_paise=5_000)

    # Insufficient funds
    txn_low = str(uuid.uuid4())
    r_low = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_low,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 6_000,
            "request_hash": _make_req_hash(amount_paise=6_000),
        },
    )
    assert r_low.status_code == 200
    assert r_low.json()["status"] == "REJECTED"
    assert r_low.json()["reason"] == "insufficient_funds"

    # Abort on REJECTED returns idempotent 200
    ra = client.post("/internal/abort", json={"txn_id": txn_low})
    assert ra.status_code == 200
    assert ra.json()["status"] == "REJECTED"
    assert ra.json()["already_final"] is True

    # Commit on REJECTED returns 409
    assert client.post("/internal/commit", json={"txn_id": txn_low}).status_code == 409

    # Inactive account rejected
    txn_frozen = str(uuid.uuid4())
    rf = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_frozen,
            "side": "DEBIT",
            "account_id": "cust-frozen",
            "amount_paise": 1_000,
            "request_hash": _make_req_hash(debit_account="cust-frozen", amount_paise=1_000),
        },
    )
    assert rf.json()["status"] == "REJECTED"
    assert rf.json()["reason"] == "account_inactive"

    # Missing account rejected
    txn_miss = str(uuid.uuid4())
    rm = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_miss,
            "side": "DEBIT",
            "account_id": "no-such-acct",
            "amount_paise": 1_000,
            "request_hash": _make_req_hash(debit_account="no-such-acct", amount_paise=1_000),
        },
    )
    assert rm.json()["status"] == "REJECTED"
    assert rm.json()["reason"] == "account_not_found"

    # Prepared debit aborted releases hold
    txn_rel = str(uuid.uuid4())
    rp = client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_rel,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 4_000,
            "request_hash": _make_req_hash(amount_paise=4_000),
        },
    )
    assert rp.json()["status"] == "PREPARED"
    assert rp.json()["held_paise"] == 4_000
    ra_rel = client.post("/internal/abort", json={"txn_id": txn_rel, "reason": "caller_cancel"})
    assert ra_rel.status_code == 200
    assert ra_rel.json()["status"] == "ABORTED"
    assert ra_rel.json()["held_paise"] == 0

    _assert_invariants_i1_i2_i3(db_path)


def test_100_concurrent_holds_exact_10_prepared_90_rejected(tmp_path: Path) -> None:
    """100 concurrent ₹100 (10,000 paise) holds against ₹1,000 (100,000 paise)."""
    db_path = tmp_path / "race.db"
    conn_init = connect(db_path)
    try:
        ledger.init_bank_db(conn_init)
        ledger.seed_accounts(
            conn_init,
            [
                {
                    "account_id": "cust-01",
                    "type": "CUSTOMER",
                    "opening_paise": 100_000,  # ₹1,000.00
                    "status": "ACTIVE",
                },
                {
                    "account_id": "CLEARING",
                    "type": "CLEARING",
                    "opening_paise": 0,
                    "status": "ACTIVE",
                },
            ],
        )
    finally:
        conn_init.close()

    req_hash = _make_req_hash(amount_paise=10_000)

    def attempt_hold(_idx: int) -> str:
        conn = connect(db_path)
        try:
            res = ledger.prepare(
                conn,
                txn_id=str(uuid.uuid4()),
                side="DEBIT",
                account_id="cust-01",
                amount_paise=10_000,  # ₹100.00
                request_hash=req_hash,
            )
            return res["status"]
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(attempt_hold, range(100)))

    assert results.count("PREPARED") == 10
    assert results.count("REJECTED") == 90

    _assert_invariants_i1_i2_i3(db_path)


def test_immutability_triggers_and_db_constraints(tmp_path: Path) -> None:
    client, db_path = _make_issuer_client(tmp_path, opening_paise=20_000)
    txn_id = str(uuid.uuid4())
    client.post(
        "/internal/prepare",
        json={
            "txn_id": txn_id,
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 5_000,
            "request_hash": _make_req_hash(amount_paise=5_000),
        },
    )
    client.post("/internal/commit", json={"txn_id": txn_id})

    conn = connect(db_path)
    try:
        # Triggers block UPDATE and DELETE on ledger_entries
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE ledger_entries SET amount_paise = 0")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM ledger_entries")

        # Triggers block UPDATE and DELETE on audit_log
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET event = 'HACKED'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log")

        # CHECK constraint prevents negative available balance on non-CLEARING
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE accounts SET held_paise = balance_paise + 1 WHERE account_id = 'cust-01'"
            )

        # UNIQUE(txn_id, account_id) blocks duplicate posting
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO ledger_entries(txn_id, account_id, amount_paise, created_at)
                VALUES (?, 'cust-01', -5000, '2026-12-23T00:00:00Z')
                """,
                (txn_id,),
            )

        # Audit chain still completely valid
        valid, count, _, _, err = verify_chain(conn)
        assert valid is True and count >= 3 and err is None
    finally:
        conn.close()

    snap = client.get("/snapshot").json()
    assert snap["audit_chain"]["valid"] is True
    assert snap["head_seq"] == snap["audit_chain"]["head_seq"]
    assert snap["head_hash"] == snap["audit_chain"]["head_hash"]
    assert snap["ledger_sum_paise"] == 0
    _assert_invariants_i1_i2_i3(db_path)


def test_seed_script_deterministic_and_idempotent(tmp_path: Path) -> None:
    iss_db = tmp_path / "seed_issuer.db"
    acq_db = tmp_path / "seed_acquirer.db"

    iss_spec = build_issuer_seed()
    acq_spec = build_acquirer_seed()
    assert len(iss_spec) == 21  # cust-01..cust-20 + CLEARING
    assert len(acq_spec) == 6   # merch-01..merch-05 + CLEARING

    ins1, tot1 = seed_sqlite_db(iss_db, "ISSUER")
    ins2, tot2 = seed_sqlite_db(iss_db, "ISSUER")
    assert (ins1, tot1) == (21, 21)
    assert (ins2, tot2) == (0, 21)

    ains1, atot1 = seed_sqlite_db(acq_db, "ACQUIRER")
    ains2, atot2 = seed_sqlite_db(acq_db, "ACQUIRER")
    assert (ains1, atot1) == (6, 6)
    assert (ains2, atot2) == (0, 6)

    _assert_invariants_i1_i2_i3(iss_db)
    _assert_invariants_i1_i2_i3(acq_db)


def test_strict_validation_rejects_bad_types(tmp_path: Path) -> None:
    client, _ = _make_issuer_client(tmp_path)
    # Non-integer amount_paise rejected
    r_float = client.post(
        "/internal/prepare",
        json={
            "txn_id": str(uuid.uuid4()),
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 100.5,
            "request_hash": _make_req_hash(amount_paise=100),
        },
    )
    assert r_float.status_code == 422

    # Non-UUID txn_id rejected
    r_bad_id = client.post(
        "/internal/prepare",
        json={
            "txn_id": "not-a-uuid",
            "side": "DEBIT",
            "account_id": "cust-01",
            "amount_paise": 100,
            "request_hash": _make_req_hash(amount_paise=100),
        },
    )
    assert r_bad_id.status_code == 422
