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
