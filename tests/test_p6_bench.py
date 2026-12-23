"""Phase 6 sanity tests: workload determinism, naive mode apply/reset, metrics formulas."""

from __future__ import annotations

from pathlib import Path
import uuid

from fastapi.testclient import TestClient

from bench.metrics import compute_metrics
from bench.workload import RequestResult, generate_payments
from services.bank.app import create_app as create_bank_app


def test_workload_determinism_and_replays() -> None:
    w1 = generate_payments(seed=7, count=40, replay_rate=0.25, tag="t")
    w2 = generate_payments(seed=7, count=40, replay_rate=0.25, tag="t")
    w3 = generate_payments(seed=8, count=40, replay_rate=0.25, tag="t")
    assert w1 == w2
    assert w1 != w3
    assert any(it.is_replay for it in w1)


def test_naive_bank_allows_duplicates_and_resets_cleanly(tmp_path: Path) -> None:
    app = create_bank_app(
        db_path=str(tmp_path / "bank.db"),
        node_name="issuer",
        node_role="ISSUER",
        mode="naive",
    )
    client = TestClient(app)
    r_reset = client.post("/_admin/reset?mode=naive")
    assert r_reset.status_code == 200 and r_reset.json()["mode"] == "naive"
    client.post(
        "/_admin/seed",
        json={
            "accounts": [
                {"account_id": "cust-01", "type": "CUSTOMER", "opening_paise": 50_000},
                {"account_id": "CLEARING", "type": "CLEARING", "opening_paise": 0},
            ]
        },
    )

    # Applying the SAME txn_id twice in naive mode double-posts (no ops dedup / no UNIQUE).
    payload = {"txn_id": str(uuid.uuid4()), "side": "DEBIT", "account_id": "cust-01", "amount_paise": 10_000}
    assert client.post("/internal/naive/apply", json=payload).json()["status"] == "APPLIED"
    assert client.post("/internal/naive/apply", json=payload).json()["status"] == "APPLIED"
    cust = next(a for a in client.get("/accounts").json() if a["account_id"] == "cust-01")
    assert cust["balance_paise"] == 30_000  # double-debited
    assert len(client.get("/ledger").json()) == 4

    # Switching back to resilient wipes DB cleanly.
    r_res = client.post("/_admin/reset?mode=resilient")
    assert r_res.status_code == 200 and r_res.json()["mode"] == "resilient"
    assert client.get("/health").json()["mode"] == "resilient"
    assert client.get("/accounts").json() == []
    assert client.get("/ledger").json() == []


def test_metrics_formulas_detect_duplicates_and_imbalance(tmp_path: Path) -> None:
    from common.db import connect
    from services.bank import ledger, naive as bank_naive
    from services.switch import naive as sw_naive

    s_db = tmp_path / "s.db"
    i_db = tmp_path / "i.db"
    a_db = tmp_path / "a.db"

    sc = connect(s_db)
    ic = connect(i_db)
    ac = connect(a_db)
    try:
        sw_naive.init_switch_naive_db(sc)
        bank_naive.init_bank_naive_db(ic)
        bank_naive.init_bank_naive_db(ac)
        ledger.seed_accounts(
            ic,
            [
                {"account_id": "cust-01", "type": "CUSTOMER", "opening_paise": 50_000},
                {"account_id": "CLEARING", "type": "CLEARING", "opening_paise": 0},
            ],
        )
        ledger.seed_accounts(
            ac,
            [
                {"account_id": "merch-01", "type": "MERCHANT", "opening_paise": 0},
                {"account_id": "CLEARING", "type": "CLEARING", "opening_paise": 0},
            ],
        )

        # Record 1 confirmed txn mapped to client_ref='ref-1', double-debit on issuer only!
        sc.execute(
            """
            INSERT INTO transactions VALUES(
              'tx-1','PAYMENT',NULL,'c1','ref-1','issuer','cust-01','acquirer','merch-01',
              10000,'CONFIRMED','COMMIT',NULL,NULL,1,1,1,'NONE',NULL,0,
              '2026-12-23T00:00:00Z','2026-12-23T00:00:00Z','2026-12-23T00:00:01Z'
            )
            """
        )
        bank_naive.apply_naive(ic, txn_id="tx-1", side="DEBIT", account_id="cust-01", amount_paise=10_000)
        bank_naive.apply_naive(ic, txn_id="tx-1", side="DEBIT", account_id="cust-01", amount_paise=10_000)
        bank_naive.apply_naive(ac, txn_id="tx-1", side="CREDIT", account_id="merch-01", amount_paise=10_000)
    finally:
        sc.close()
        ic.close()
        ac.close()

    intent = generate_payments(seed=1, count=1, tag="m")[0]
    intent = type(intent)(
        seq=0,
        client_ref="ref-1",
        idem_key="ref-1",
        debit_account="cust-01",
        credit_account="merch-01",
        amount_paise=10_000,
    )
    m = compute_metrics(
        mode="naive",
        scenario="UNIT",
        seed=1,
        results=[
            RequestResult(
                intent=intent,
                status_code=200,
                txn_id="tx-1",
                state="CONFIRMED",
                accept_ms=12.5,
                valid_within_3s=True,
            )
        ],
        wall_seconds=1.0,
        switch_db=s_db,
        issuer_db=i_db,
        acquirer_db=a_db,
    )
    assert m["duplicate_debits"] == 1
    assert m["duplicate_credits"] == 0
    assert m["balance_discrepancy_paise"] == 10_000
    assert m["cross_ledger_imbalance_paise"] == 10_000
    assert m["invariants_ok"] is False


def test_naive_replay_payload_identity() -> None:
    """Every is_replay=True intent must carry byte-identical payload and Idempotency-Key."""
    import json

    intents = generate_payments(seed=1, count=60, replay_rate=0.2, tag="replay-id")
    originals: dict[str, tuple[str, str]] = {}
    replays_checked = 0

    for it in intents:
        payload = json.dumps(
            {
                "debit_node": "issuer",
                "debit_account": it.debit_account,
                "credit_node": "acquirer",
                "credit_account": it.credit_account,
                "amount_paise": it.amount_paise,
                "client_id": it.client_id,
                "client_ref": it.client_ref,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        if not it.is_replay:
            originals[it.client_ref] = (it.idem_key, payload)
        else:
            assert it.client_ref in originals
            orig_key, orig_payload = originals[it.client_ref]
            assert it.idem_key == orig_key
            assert payload == orig_payload
            replays_checked += 1

    assert replays_checked > 0


def test_format_payment_flags_and_anchor_ordering(tmp_path: Path) -> None:
    from common.db import connect
    from services.reconciler.app import _check_and_record_anchor, _init_recon_db
    from services.switch import lifecycle

    # 1) format_payment semantic flags for REVERSED
    s_conn = connect(tmp_path / "sw_flags.db")
    try:
        lifecycle.init_switch_db(s_conn)
        txn_id = str(uuid.uuid4())
        now = "2026-12-23T00:00:00Z"
        s_conn.execute(
            """
            INSERT INTO transactions(
              txn_id, kind, original_txn_id, client_id, client_ref,
              debit_node, debit_account, credit_node, credit_account,
              amount_paise, state, decision, debit_vote, credit_vote,
              debit_ack, credit_ack, sent_any, review_status, fail_reason,
              version, deadline_at, created_at, updated_at
            )
            VALUES (?, 'PAYMENT', NULL, 'c1', 'r1',
                    'issuer', 'cust-01', 'acquirer', 'merch-01',
                    1000, 'REVERSED', 'COMMIT', 'PREPARED', 'PREPARED',
                    1, 1, 1, 'NONE', NULL,
                    0, ?, ?, ?)
            """,
            (txn_id, now, now, now),
        )
        row = s_conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        formatted = lifecycle.format_payment(row)
        assert formatted["settled"] is False
        assert formatted["reversed"] is True
        assert formatted["terminal"] is True
    finally:
        s_conn.close()

    # 2) chain_anchors orders by seq DESC (not insertion rowid DESC)
    r_conn = connect(tmp_path / "recon_anchors.db")
    try:
        _init_recon_db(r_conn)
        # Insert higher seq FIRST, lower seq SECOND so rowid order != seq order
        r_conn.execute(
            "INSERT INTO chain_anchors(run_id, node, seq, hash) VALUES ('run-1', 'issuer', 10, ?)",
            ("a" * 64,),
        )
        r_conn.execute(
            "INSERT INTO chain_anchors(run_id, node, seq, hash) VALUES ('run-2', 'issuer', 5, ?)",
            ("b" * 64,),
        )
        # Comparing seq=9 must detect rollback against anchored seq=10 (not seq=5!)
        ok, err = _check_and_record_anchor(
            r_conn, run_id="run-3", node="issuer", seq=9, head_hash="c" * 64
        )
        assert ok is False and err is not None and "10" in err
    finally:
        r_conn.close()
