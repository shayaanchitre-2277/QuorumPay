"""Phase 4 chaos tests: rules, seeded schedule, cockpit pass-through, S2/S3/S4, drops."""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

import httpx

from services.chaos.rules import RuleEngine, compute_schedule_bucket, extract_verb
from tests.conftest import (
    ACQUIRER_URL,
    CHAOS_URL,
    ISSUER_URL,
    SWITCH_URL,
    wait_for_txn_state,
)


def _submit_payment(
    cust_id: str,
    merch_id: str,
    amount_paise: int,
    *,
    idem_key: str,
    client_ref: str | None = None,
) -> httpx.Response:
    return httpx.post(
        f"{SWITCH_URL}/payments",
        json={
            "debit_node": "issuer",
            "debit_account": cust_id,
            "credit_node": "acquirer",
            "credit_account": merch_id,
            "amount_paise": amount_paise,
            "client_id": "p4-chaos",
            "client_ref": client_ref or idem_key,
        },
        headers={"Idempotency-Key": idem_key},
        timeout=10.0,
    )


def test_rule_engine_verbs_ttl_count_and_seeded_schedule() -> None:
    """Unit-check verb extraction, bidirectional partition, count/TTL expiry, and schedule."""
    assert extract_verb("internal/prepare") == "prepare"
    assert extract_verb("/internal/commit") == "commit"
    assert extract_verb("internal/abort") == "abort"
    assert extract_verb("health") == "any"

    engine = RuleEngine()
    p = engine.add_rule(
        {"action": "partition", "between": ["switch", "acquirer"], "count": 2}
    )
    assert engine.match(source="switch", target="acquirer", verb="prepare", headers={})[0]["action"] == "partition"
    assert engine.match(source="acquirer", target="switch", verb="commit", headers={})[0]["action"] == "partition"
    # Expired after 2 hits
    assert engine.match(source="switch", target="acquirer", verb="prepare", headers={}) == []
    assert engine.list_rules() == []
    assert p["simulation_only"] is True

    # TTL expiry
    engine.add_rule({"action": "drop_request", "target": "issuer", "ttl_s": 0.05})
    time.sleep(0.08)
    assert engine.list_rules() == []

    # Deterministic seeded schedule reproducibility
    b1 = compute_schedule_bucket(seed="42", client_ref="r1", leg="DEBIT", phase="commit", attempt="1")
    b2 = compute_schedule_bucket(seed="42", client_ref="r1", leg="DEBIT", phase="commit", attempt="1")
    b3 = compute_schedule_bucket(seed="43", client_ref="r1", leg="DEBIT", phase="commit", attempt="1")
    assert b1 == b2
    assert b1 != b3

    engine.set_schedule(
        {
            "enabled": True,
            "seed": "42",
            "drop_request_rate": 1.0,
            "drop_response_rate": 0.0,
            "delay_rate": 0.0,
            "delay_ms": 100,
        }
    )
    m = engine.match(
        source="switch",
        target="issuer",
        verb="prepare",
        headers={"X-Client-Ref": "r1", "X-Leg": "DEBIT", "X-Attempt": "1"},
    )
    assert len(m) == 1 and m[0]["action"] == "drop_request" and m[0]["origin"] == "schedule"


def test_cockpit_passthrough_bypasses_chaos_rules(clean_chaos: str) -> None:
    """Non-faulted /cockpit-api/* forwards to services and supervisors even during partition."""
    r_rule = httpx.post(
        f"{clean_chaos}/rules",
        json={"action": "partition", "between": ["switch", "acquirer"]},
        timeout=5.0,
    )
    assert r_rule.status_code == 201

    for target in ("switch", "issuer", "acquirer", "reconciler"):
        r = httpx.get(f"{clean_chaos}/cockpit-api/{target}/health", timeout=5.0)
        assert r.status_code == 200, (target, r.text)

    for sup in ("sup-switch", "sup-issuer", "sup-acquirer"):
        r = httpx.get(f"{clean_chaos}/cockpit-api/{sup}/status", timeout=5.0)
        assert r.status_code == 200, (sup, r.text)
        assert r.json()["running"] is True


def test_s2_replay_and_duplicate_commit_storm(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """S2: 5x duplicate commit rule + repeated same-key client requests -> 1 posting."""
    cust_id, merch_id = make_account_pair("p4-s2", opening_paise=100_000)

    r_rule = httpx.post(
        f"{clean_chaos}/rules",
        json={"action": "duplicate", "source": "switch", "verb": "commit", "times": 5},
        timeout=5.0,
    )
    assert r_rule.status_code == 201

    idem = f"p4-s2-{uuid.uuid4().hex[:8]}"
    r1 = _submit_payment(cust_id, merch_id, 15_000, idem_key=idem)
    assert r1.status_code == 202
    txn_id = r1.json()["txn_id"]

    # Replay client request multiple times with same Idempotency-Key
    for _ in range(5):
        rr = _submit_payment(cust_id, merch_id, 15_000, idem_key=idem)
        assert rr.status_code in (200, 202)
        assert rr.json()["txn_id"] == txn_id

    final = wait_for_txn_state(txn_id, "CONFIRMED", timeout=20.0)
    assert final["settled"] is True

    # Confirm duplicate faults were actually injected on both commit legs
    events = httpx.get(f"{clean_chaos}/events", timeout=5.0).json()["events"]
    dup_events = [e for e in events if e["action"] == "duplicate" and e["verb"] == "commit"]
    assert len(dup_events) >= 2

    # Confirm EXACTLY 1 debit pair on issuer and 1 credit pair on acquirer
    iss_rows = [e for e in httpx.get(f"{ISSUER_URL}/ledger", timeout=5.0).json() if e["txn_id"] == txn_id]
    acq_rows = [e for e in httpx.get(f"{ACQUIRER_URL}/ledger", timeout=5.0).json() if e["txn_id"] == txn_id]
    assert len(iss_rows) == 2
    assert len(acq_rows) == 2

    check_invariants()


def test_s3_delayed_commit_stays_pending_then_confirms(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """S3: 5000ms delay_response on commit with 2.0s switch timeout -> PENDING then CONFIRMED."""
    cust_id, merch_id = make_account_pair("p4-s3", opening_paise=100_000)

    r_rule = httpx.post(
        f"{clean_chaos}/rules",
        json={
            "action": "delay_response",
            "source": "switch",
            "target": "acquirer",
            "verb": "commit",
            "ms": 5000,
            "count": 1,
        },
        timeout=5.0,
    )
    assert r_rule.status_code == 201

    idem = f"p4-s3-{uuid.uuid4().hex[:8]}"
    r = _submit_payment(cust_id, merch_id, 12_000, idem_key=idem)
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]

    # Observe payment while delay is active: must NOT falsely report settled=True
    saw_pending_commit = False
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        st = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0).json()
        if st["state"] == "PENDING" and st["decision"] == "COMMIT":
            assert st["settled"] is False
            saw_pending_commit = True
            break
        time.sleep(0.1)
    assert saw_pending_commit, "Expected to observe PENDING state with decision=COMMIT during 5s delay"

    # Wait for retry after 2.0s timeout to converge cleanly
    final = wait_for_txn_state(txn_id, "CONFIRMED", timeout=20.0)
    assert final["settled"] is True

    events = httpx.get(f"{clean_chaos}/events", timeout=5.0).json()["events"]
    assert any(
        e["action"] == "delay_response" and e["target"] == "acquirer" and e["ms"] == 5000
        for e in events
    )

    acq_rows = [e for e in httpx.get(f"{ACQUIRER_URL}/ledger", timeout=5.0).json() if e["txn_id"] == txn_id]
    assert len(acq_rows) == 2

    check_invariants()


def test_drop_request_and_drop_response_converge(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """drop_request (503) and drop_response after commit (504) retry cleanly to CONFIRMED."""
    cust_id, merch_id = make_account_pair("p4-drop", opening_paise=100_000)

    httpx.post(
        f"{clean_chaos}/rules",
        json={
            "action": "drop_request",
            "source": "switch",
            "target": "issuer",
            "verb": "prepare",
            "count": 1,
        },
        timeout=5.0,
    ).raise_for_status()
    httpx.post(
        f"{clean_chaos}/rules",
        json={
            "action": "drop_response",
            "source": "switch",
            "target": "acquirer",
            "verb": "commit",
            "count": 1,
        },
        timeout=5.0,
    ).raise_for_status()

    idem = f"p4-drop-{uuid.uuid4().hex[:8]}"
    r = _submit_payment(cust_id, merch_id, 9_000, idem_key=idem)
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]

    final = wait_for_txn_state(txn_id, "CONFIRMED", timeout=20.0)
    assert final["settled"] is True

    events = httpx.get(f"{clean_chaos}/events", timeout=5.0).json()["events"]
    assert any(e["action"] == "drop_request" and e["target"] == "issuer" for e in events)
    assert any(e["action"] == "drop_response" and e["target"] == "acquirer" for e in events)

    iss_rows = [e for e in httpx.get(f"{ISSUER_URL}/ledger", timeout=5.0).json() if e["txn_id"] == txn_id]
    acq_rows = [e for e in httpx.get(f"{ACQUIRER_URL}/ledger", timeout=5.0).json() if e["txn_id"] == txn_id]
    assert len(iss_rows) == 2
    assert len(acq_rows) == 2

    check_invariants()


def test_s4_mid_flight_partition_aborts_and_converges(
    clean_chaos: str,
    make_account_pair: Callable[..., tuple[str, str]],
    check_invariants: Callable[[], dict[str, Any]],
) -> None:
    """S4: switch<->acquirer partition never falsely confirms, aborts after 10s, converges."""
    cust_id, merch_id = make_account_pair("p4-s4", opening_paise=100_000)

    r_part = httpx.post(
        f"{clean_chaos}/rules",
        json={"action": "partition", "between": ["switch", "acquirer"]},
        timeout=5.0,
    )
    assert r_part.status_code == 201
    part_id = r_part.json()["id"]

    idem = f"p4-s4-{uuid.uuid4().hex[:8]}"
    r = _submit_payment(cust_id, merch_id, 20_000, idem_key=idem)
    assert r.status_code == 202
    txn_id = r.json()["txn_id"]

    # Wait until the 10s deadline expires while partitioned: must NEVER be CONFIRMED
    deadline = time.monotonic() + 14.0
    decision_aborted = False
    while time.monotonic() < deadline:
        st = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0).json()
        assert st["state"] != "CONFIRMED"
        assert st["settled"] is False
        if st["decision"] == "ABORT":
            decision_aborted = True
            break
        time.sleep(0.3)
    assert decision_aborted, "Expected switch deadline sweep to decide ABORT under partition"

    # Heal partition and redrive if acquirer abort row was already parked
    httpx.delete(f"{clean_chaos}/rules/{part_id}", timeout=5.0).raise_for_status()
    httpx.post(f"{SWITCH_URL}/internal/redrive/{txn_id}", timeout=5.0).raise_for_status()

    final = wait_for_txn_state(txn_id, "FAILED", timeout=20.0)
    assert final["decision"] == "ABORT"
    assert final["settled"] is False

    # Zero net balance change and zero held funds on both banks
    cust = next(a for a in httpx.get(f"{ISSUER_URL}/accounts", timeout=5.0).json() if a["account_id"] == cust_id)
    merch = next(a for a in httpx.get(f"{ACQUIRER_URL}/accounts", timeout=5.0).json() if a["account_id"] == merch_id)
    assert cust["balance_paise"] == 100_000 and cust["held_paise"] == 0
    assert merch["balance_paise"] == 0 and merch["held_paise"] == 0

    check_invariants()
