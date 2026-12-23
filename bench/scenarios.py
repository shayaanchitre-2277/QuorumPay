"""Benchmark scenario runners (S1-S6 + multi-seed MIXED) for naive and resilient modes."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from bench.metrics import compute_metrics
from bench.workload import (
    PaymentIntent,
    RequestResult,
    generate_payments,
    submit_batch,
    submit_one,
)

SWITCH_URL = os.environ.get("SWITCH_URL", "http://switch:8001").rstrip("/")
ISSUER_URL = os.environ.get("ISSUER_URL", "http://issuer:8002").rstrip("/")
ACQUIRER_URL = os.environ.get("ACQUIRER_URL", "http://acquirer:8003").rstrip("/")
RECON_URL = os.environ.get("RECONCILER_URL", "http://reconciler:8004").rstrip("/")
CHAOS_URL = os.environ.get("CHAOS_URL", "http://chaos:8100").rstrip("/")

SWITCH_CTRL = os.environ.get("SWITCH_CONTROL_URL", "http://switch:9001").rstrip("/")
ISSUER_CTRL = os.environ.get("ISSUER_CONTROL_URL", "http://issuer:9002").rstrip("/")
ACQUIRER_CTRL = os.environ.get("ACQUIRER_CONTROL_URL", "http://acquirer:9003").rstrip("/")

SWITCH_DB = os.environ.get("SWITCH_DB_PATH", "/data/switch/switch.db")
ISSUER_DB = os.environ.get("ISSUER_DB_PATH", "/data/issuer/issuer.db")
ACQUIRER_DB = os.environ.get("ACQUIRER_DB_PATH", "/data/acquirer/acquirer.db")
RECON_DB = os.environ.get("RECON_DB_PATH", "/data/recon/reconciler.db")


def ensure_all_up() -> None:
    for ctrl in (SWITCH_CTRL, ISSUER_CTRL, ACQUIRER_CTRL):
        st = httpx.get(f"{ctrl}/status", timeout=5.0).json()
        if not st["running"]:
            httpx.post(f"{ctrl}/start", timeout=15.0).raise_for_status()
    for url in (SWITCH_URL, ISSUER_URL, ACQUIRER_URL, RECON_URL, CHAOS_URL):
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/health", timeout=2.0).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)


def clear_chaos() -> None:
    httpx.post(f"{CHAOS_URL}/rules/clear", timeout=5.0).raise_for_status()
    httpx.post(f"{CHAOS_URL}/schedule/clear", timeout=5.0).raise_for_status()
    httpx.post(f"{CHAOS_URL}/events/clear", timeout=5.0).raise_for_status()


def reset_and_seed(mode: str, *, customer_opening: int = 10_000_000) -> None:
    """Wipe all 4 DBs into *mode*, clear chaos, and seed identical fictional accounts."""
    clear_chaos()
    ensure_all_up()
    for url in (SWITCH_URL, ISSUER_URL, ACQUIRER_URL):
        httpx.post(f"{url}/_admin/reset?mode={mode}", timeout=10.0).raise_for_status()
    httpx.post(f"{RECON_URL}/_admin/reset", timeout=10.0).raise_for_status()

    iss_accounts = [
        {
            "account_id": f"cust-{i:02d}",
            "type": "CUSTOMER",
            "opening_paise": customer_opening,
            "status": "ACTIVE",
        }
        for i in range(1, 21)
    ] + [
        {
            "account_id": "cust-race",
            "type": "CUSTOMER",
            "opening_paise": 100_000,  # ₹1,000.00 for 100×₹100 contention batch
            "status": "ACTIVE",
        },
        {
            "account_id": "CLEARING",
            "type": "CLEARING",
            "opening_paise": 0,
            "status": "ACTIVE",
        },
    ]
    acq_accounts = [
        {
            "account_id": f"merch-{i:02d}",
            "type": "MERCHANT",
            "opening_paise": 0,
            "status": "ACTIVE",
        }
        for i in range(1, 6)
    ] + [
        {
            "account_id": "CLEARING",
            "type": "CLEARING",
            "opening_paise": 0,
            "status": "ACTIVE",
        }
    ]
    httpx.post(
        f"{ISSUER_URL}/_admin/seed", json={"accounts": iss_accounts}, timeout=10.0
    ).raise_for_status()
    httpx.post(
        f"{ACQUIRER_URL}/_admin/seed", json={"accounts": acq_accounts}, timeout=10.0
    ).raise_for_status()


def wait_drain(timeout: float = 40.0) -> None:
    """Wait until no non-terminal transactions remain (or timeout)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        txns = httpx.get(f"{SWITCH_URL}/payments", timeout=10.0).json()
        pending = [t for t in txns if t["state"] not in ("CONFIRMED", "FAILED", "REVERSED")]
        if not pending:
            return
        time.sleep(0.25)


def wait_issuer_stopped_and_restart(timeout: float = 15.0) -> tuple[float, float]:
    """Wait for issuer to crash, restart via :9002/start, return (health_ms, restart_ts)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = httpx.get(f"{ISSUER_CTRL}/status", timeout=5.0).json()
        if not st["running"]:
            break
        time.sleep(0.1)
    t_restart = time.monotonic()
    httpx.post(f"{ISSUER_CTRL}/start", timeout=15.0).raise_for_status()
    while time.monotonic() < t_restart + 15.0:
        try:
            if httpx.get(f"{ISSUER_URL}/health", timeout=2.0).status_code == 200:
                return (time.monotonic() - t_restart) * 1000.0, t_restart
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    return (time.monotonic() - t_restart) * 1000.0, t_restart


def run_reconcile_until_clean() -> tuple[float, dict[str, Any]]:
    t0 = time.monotonic()
    res = httpx.post(f"{RECON_URL}/reconcile/run?grace_s=0", timeout=30.0).json()
    wait_drain(timeout=20.0)
    return (time.monotonic() - t0) * 1000.0, res


def run_s1(mode: str, seed: int = 1) -> dict[str, Any]:
    """S1: 500 concurrent payments + 100x₹100 contention against ₹1,000 balance."""
    reset_and_seed(mode)
    intents = generate_payments(seed=seed, count=500, replay_rate=0.0, tag="s1")

    t_start = time.monotonic()
    all_results: list[RequestResult] = []
    # Run in waves of 50 so every payment stays well inside its 10s coordinator deadline.
    for offset in range(0, 500, 50):
        wave = intents[offset : offset + 50]
        res, _ = submit_batch(SWITCH_URL, wave, concurrency=50, timeout=20.0)
        all_results.extend(res)
        if mode == "resilient":
            wait_drain(timeout=30.0)

    # 100 concurrent ₹100 (10,000 paise) against ₹1,000 (100,000 paise) cust-race
    race_intents = [
        PaymentIntent(
            seq=500 + i,
            client_ref=f"s1-race-{seed}-{i:03d}",
            idem_key=f"s1-race-{seed}-{i:03d}",
            debit_account="cust-race",
            credit_account=f"merch-{(i % 5) + 1:02d}",
            amount_paise=10_000,
            client_id="bench-race",
        )
        for i in range(100)
    ]
    race_res, _ = submit_batch(SWITCH_URL, race_intents, concurrency=50, timeout=20.0)
    all_results.extend(race_res)
    if mode == "resilient":
        wait_drain(timeout=30.0)
    wall = max(0.001, time.monotonic() - t_start)

    race_confirmed = sum(
        1
        for t in httpx.get(f"{SWITCH_URL}/payments", timeout=10.0).json()
        if t["debit_account"] == "cust-race" and t["state"] == "CONFIRMED"
    )
    return compute_metrics(
        mode=mode,
        scenario="S1",
        seed=seed,
        results=all_results,
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        notes=f"race_100x100_confirmed={race_confirmed}/10",
    )


def run_s2(mode: str, seed: int = 1) -> dict[str, Any]:
    """S2: 50 simultaneous same-key requests + 5x duplicate commit/apply rule."""
    reset_and_seed(mode)
    verb = "commit" if mode == "resilient" else "apply"
    httpx.post(
        f"{CHAOS_URL}/rules",
        json={"action": "duplicate", "source": "switch", "verb": verb, "times": 5},
        timeout=5.0,
    ).raise_for_status()

    ref = f"s2-storm-{seed}"
    intents = [
        PaymentIntent(
            seq=i,
            client_ref=ref,
            idem_key=ref,
            debit_account="cust-01",
            credit_account="merch-01",
            amount_paise=10_000,
            client_id="bench",
            is_replay=(i > 0),
        )
        for i in range(50)
    ]
    results, wall = submit_batch(SWITCH_URL, intents, concurrency=50, timeout=20.0)
    if mode == "resilient":
        wait_drain(timeout=20.0)
    clear_chaos()

    return compute_metrics(
        mode=mode,
        scenario="S2",
        seed=seed,
        results=results,
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        notes=f"50x_same_key + 5x_dup_{verb}",
    )


def run_s3(mode: str, seed: int = 1) -> dict[str, Any]:
    """S3: 5000ms delay_response on commit/apply with 2.0s timeout."""
    reset_and_seed(mode)
    verb = "commit" if mode == "resilient" else "apply"
    httpx.post(
        f"{CHAOS_URL}/rules",
        json={
            "action": "delay_response",
            "source": "switch",
            "target": "acquirer",
            "verb": verb,
            "ms": 5000,
            "count": 1,
        },
        timeout=5.0,
    ).raise_for_status()

    ref = f"s3-delay-{seed}"
    intent = PaymentIntent(
        seq=0,
        client_ref=ref,
        idem_key=ref,
        debit_account="cust-01",
        credit_account="merch-01",
        amount_paise=12_000,
        client_id="bench",
    )
    t0 = time.monotonic()
    res = submit_one(SWITCH_URL, intent, timeout=20.0)
    if mode == "resilient":
        wait_drain(timeout=20.0)
    wall = max(0.001, time.monotonic() - t0)
    clear_chaos()

    return compute_metrics(
        mode=mode,
        scenario="S3",
        seed=seed,
        results=[res],
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        notes=f"5000ms_delay_{verb}_2s_timeout",
    )


def run_s4(mode: str, seed: int = 1) -> dict[str, Any]:
    """S4: 30s switch<->acquirer partition under active load, then heal + reconcile."""
    reset_and_seed(mode)
    part_id = httpx.post(
        f"{CHAOS_URL}/rules",
        json={"action": "partition", "between": ["switch", "acquirer"]},
        timeout=5.0,
    ).json()["id"]

    intents = generate_payments(seed=seed, count=10, tag="s4")
    t0 = time.monotonic()
    results, _ = submit_batch(SWITCH_URL, intents, concurrency=10, timeout=20.0)
    time.sleep(30.0)

    # Heal partition
    httpx.delete(f"{CHAOS_URL}/rules/{part_id}", timeout=5.0).raise_for_status()
    t_heal = time.monotonic()
    conv_ms: float | None = None
    if mode == "resilient":
        run_reconcile_until_clean()
        conv_ms = (time.monotonic() - t_heal) * 1000.0
    wall = max(0.001, time.monotonic() - t0)
    clear_chaos()

    return compute_metrics(
        mode=mode,
        scenario="S4",
        seed=seed,
        results=results,
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        convergence_time_ms=conv_ms,
        notes="30s_partition_switch_acquirer",
    )


def run_s5(mode: str, seed: int = 1) -> dict[str, Any]:
    """S5: real issuer os._exit(137) after debit commit, before HTTP reply."""
    reset_and_seed(mode)
    httpx.post(
        f"{ISSUER_URL}/_chaos/crashpoint",
        json={"point": "after_commit_before_reply"},
        timeout=5.0,
    ).raise_for_status()

    ref = f"s5-crash-{seed}"
    intent = PaymentIntent(
        seq=0,
        client_ref=ref,
        idem_key=ref,
        debit_account="cust-01",
        credit_account="merch-01",
        amount_paise=15_000,
        client_id="bench",
    )
    t0 = time.monotonic()
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(submit_one, SWITCH_URL, intent, timeout=20.0)
        health_ms, t_restart = wait_issuer_stopped_and_restart(timeout=15.0)
        res = fut.result()

    backlog_ms: float | None = None
    conv_ms: float | None = None
    if mode == "resilient":
        wait_drain(timeout=25.0)
        conv_ms, _ = run_reconcile_until_clean()
        backlog_ms = (time.monotonic() - t_restart) * 1000.0
    wall = max(0.001, time.monotonic() - t0)
    clear_chaos()

    return compute_metrics(
        mode=mode,
        scenario="S5",
        seed=seed,
        results=[res],
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        convergence_time_ms=conv_ms,
        recovery_health_ms=health_ms,
        recovery_backlog_ms=backlog_ms,
        notes="issuer_os_exit_137_after_debit_commit",
    )


def run_s6(mode: str, seed: int = 1) -> dict[str, Any]:
    """S6: Split outcome (resilient escalates cleanly; naive N/A noted honestly)."""
    reset_and_seed(mode)
    if mode == "naive":
        return compute_metrics(
            mode=mode,
            scenario="S6",
            seed=seed,
            results=[],
            wall_seconds=1.0,
            switch_db=SWITCH_DB,
            issuer_db=ISSUER_DB,
            acquirer_db=ACQUIRER_DB,
            recon_db=RECON_DB,
            notes="N/A: naive has no prepare/hold or reconciler",
        )

    httpx.post(
        f"{CHAOS_URL}/rules",
        json={
            "action": "drop_request",
            "source": "switch",
            "target": "issuer",
            "verb": "commit",
        },
        timeout=5.0,
    ).raise_for_status()

    ref = f"s6-split-{seed}"
    intent = PaymentIntent(
        seq=0,
        client_ref=ref,
        idem_key=ref,
        debit_account="cust-01",
        credit_account="merch-01",
        amount_paise=25_000,
        client_id="bench",
    )
    t0 = time.monotonic()
    res = submit_one(SWITCH_URL, intent, timeout=10.0)
    txn_id = res.txn_id or ""

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        iss_ops = httpx.get(f"{ISSUER_URL}/ops", timeout=5.0).json()
        acq_ops = httpx.get(f"{ACQUIRER_URL}/ops", timeout=5.0).json()
        i_op = next((o for o in iss_ops if o["txn_id"] == txn_id), None)
        a_op = next((o for o in acq_ops if o["txn_id"] == txn_id), None)
        if i_op and a_op and i_op["status"] == "PREPARED" and a_op["status"] == "COMMITTED":
            break
        time.sleep(0.15)

    httpx.post(f"{ISSUER_URL}/_chaos/force-abort/{txn_id}", timeout=5.0).raise_for_status()
    clear_chaos()
    conv_ms, _ = run_reconcile_until_clean()
    wall = max(0.001, time.monotonic() - t0)

    return compute_metrics(
        mode=mode,
        scenario="S6",
        seed=seed,
        results=[res],
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        convergence_time_ms=conv_ms,
        allow_in_flight_i4=True,
        notes="intentional_split_escalated_to_manual_review",
    )


def run_mixed(mode: str, seed: int) -> dict[str, Any]:
    """MIXED: 60 payments, 10% replays, 5% drop_req/drop_resp/delay(3s), 1 crash, 1 15s partition."""
    reset_and_seed(mode)
    httpx.post(
        f"{CHAOS_URL}/schedule",
        json={
            "enabled": True,
            "seed": str(seed),
            "drop_request_rate": 0.05,
            "drop_response_rate": 0.05,
            "delay_rate": 0.05,
            "delay_ms": 3000,
        },
        timeout=5.0,
    ).raise_for_status()

    intents = generate_payments(seed=seed, count=60, replay_rate=0.10, tag="mixed")
    t0 = time.monotonic()
    all_results: list[RequestResult] = []

    # Wave 1: 25 payments under seeded faults
    r1, _ = submit_batch(SWITCH_URL, intents[:25], concurrency=15, timeout=20.0)
    all_results.extend(r1)

    # Inject 1 real issuer crash during Wave 2 (15 payments)
    httpx.post(
        f"{ISSUER_URL}/_chaos/crashpoint",
        json={"point": "after_commit_before_reply"},
        timeout=5.0,
    ).raise_for_status()
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(submit_batch, SWITCH_URL, intents[25:40], concurrency=10, timeout=20.0)
        health_ms, t_restart = wait_issuer_stopped_and_restart(timeout=15.0)
        r2, _ = fut.result()
    all_results.extend(r2)

    # Inject 1 temporary 15s switch<->acquirer partition during Wave 3 (20 payments)
    part_id = httpx.post(
        f"{CHAOS_URL}/rules",
        json={"action": "partition", "between": ["switch", "acquirer"]},
        timeout=5.0,
    ).json()["id"]
    r3, _ = submit_batch(SWITCH_URL, intents[40:], concurrency=10, timeout=20.0)
    all_results.extend(r3)
    time.sleep(15.0)

    # Heal all faults and drain/reconcile
    httpx.delete(f"{CHAOS_URL}/rules/{part_id}", timeout=5.0).raise_for_status()
    httpx.post(f"{CHAOS_URL}/schedule/clear", timeout=5.0).raise_for_status()
    t_heal = time.monotonic()
    conv_ms: float | None = None
    backlog_ms: float | None = None
    if mode == "resilient":
        wait_drain(timeout=30.0)
        run_reconcile_until_clean()
        conv_ms = (time.monotonic() - t_heal) * 1000.0
        backlog_ms = (time.monotonic() - t_restart) * 1000.0
    wall = max(0.001, time.monotonic() - t0)
    clear_chaos()

    return compute_metrics(
        mode=mode,
        scenario="MIXED",
        seed=seed,
        results=all_results,
        wall_seconds=wall,
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
        recon_db=RECON_DB,
        convergence_time_ms=conv_ms,
        recovery_health_ms=health_ms,
        recovery_backlog_ms=backlog_ms,
        notes="10%replay+5%drop_req/resp/delay3s+crash+15spart",
    )
