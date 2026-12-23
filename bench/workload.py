"""Deterministic seeded payment workload generator and HTTP driver."""

from __future__ import annotations

import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class PaymentIntent:
    """One logical payment intent (or client replay sharing client_ref & idem_key).

    ``is_replay`` is a driver-side measurement label and is never sent to the switch.
    """

    seq: int
    client_ref: str
    idem_key: str
    debit_account: str
    credit_account: str
    amount_paise: int
    client_id: str = "bench"
    is_replay: bool = False


@dataclass
class RequestResult:
    intent: PaymentIntent
    status_code: int | None
    txn_id: str | None
    state: str | None
    accept_ms: float
    valid_within_3s: bool
    error: str | None = None


def generate_payments(
    *,
    seed: int,
    count: int,
    num_customers: int = 20,
    num_merchants: int = 5,
    replay_rate: float = 0.0,
    min_paise: int = 1_000,
    max_paise: int = 5_000,
    tag: str = "s1",
) -> list[PaymentIntent]:
    """Generate deterministic logical payment intents (with optional client replays)."""
    rng = random.Random(seed)
    intents: list[PaymentIntent] = []
    logical_pool: list[PaymentIntent] = []

    for i in range(count):
        if logical_pool and rng.random() < replay_rate:
            orig = rng.choice(logical_pool)
            intents.append(
                PaymentIntent(
                    seq=i,
                    client_ref=orig.client_ref,
                    idem_key=orig.idem_key,
                    debit_account=orig.debit_account,
                    credit_account=orig.credit_account,
                    amount_paise=orig.amount_paise,
                    client_id=orig.client_id,
                    is_replay=True,
                )
            )
            continue

        cust = f"cust-{(rng.randrange(num_customers) + 1):02d}"
        merch = f"merch-{(rng.randrange(num_merchants) + 1):02d}"
        amount = rng.randrange(min_paise // 100, (max_paise // 100) + 1) * 100
        ref = f"{tag}-s{seed}-{i:04d}"
        intent = PaymentIntent(
            seq=i,
            client_ref=ref,
            idem_key=ref,
            debit_account=cust,
            credit_account=merch,
            amount_paise=amount,
            client_id="bench",
            is_replay=False,
        )
        intents.append(intent)
        logical_pool.append(intent)
    return intents


def submit_one(
    switch_url: str,
    intent: PaymentIntent,
    *,
    timeout: float = 15.0,
) -> RequestResult:
    """Send a single payment POST and record timing and availability."""
    t0 = time.monotonic()
    payload = {
        "debit_node": "issuer",
        "debit_account": intent.debit_account,
        "credit_node": "acquirer",
        "credit_account": intent.credit_account,
        "amount_paise": intent.amount_paise,
        "client_id": intent.client_id,
        "client_ref": intent.client_ref,
    }
    try:
        resp = httpx.post(
            f"{switch_url.rstrip('/')}/payments",
            json=payload,
            headers={"Idempotency-Key": intent.idem_key},
            timeout=timeout,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        valid = resp.status_code in (200, 202) and elapsed_ms <= 3000.0
        return RequestResult(
            intent=intent,
            status_code=resp.status_code,
            txn_id=body.get("txn_id"),
            state=body.get("state"),
            accept_ms=elapsed_ms,
            valid_within_3s=valid,
            error=None if resp.status_code in (200, 202) else resp.text[:200],
        )
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return RequestResult(
            intent=intent,
            status_code=None,
            txn_id=None,
            state=None,
            accept_ms=elapsed_ms,
            valid_within_3s=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def submit_batch(
    switch_url: str,
    intents: list[PaymentIntent],
    *,
    concurrency: int = 50,
    timeout: float = 15.0,
) -> tuple[list[RequestResult], float]:
    """Execute *intents* concurrently and return ``(results, wall_seconds)``."""
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        results = list(
            pool.map(lambda it: submit_one(switch_url, it, timeout=timeout), intents)
        )
    return results, max(0.001, time.monotonic() - t0)


def percentile(values: list[float], p: float) -> float | None:
    """Compute linear-interpolated percentile *p* (0..100) or None if empty."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (p / 100.0) * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 2)


def logical_expected_outcomes(
    results: list[RequestResult],
    final_txns: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Collapse per-attempt results into expected logical request outcomes by client_ref."""
    by_ref: dict[str, dict[str, Any]] = {}
    for res in results:
        ref = res.intent.client_ref
        entry = by_ref.setdefault(
            ref,
            {
                "debit_account": res.intent.debit_account,
                "credit_account": res.intent.credit_account,
                "amount_paise": res.intent.amount_paise,
                "txn_ids": set(),
                "states": set(),
                "accepted_2xx": False,
                "error": False,
            },
        )
        if res.status_code in (200, 202):
            entry["accepted_2xx"] = True
        else:
            entry["error"] = True
        if res.txn_id:
            entry["txn_ids"].add(res.txn_id)
            ft = final_txns.get(res.txn_id)
            if ft:
                entry["states"].add(ft["state"])
        elif res.state:
            entry["states"].add(res.state)

    outcomes: dict[str, dict[str, Any]] = {}
    for ref, entry in by_ref.items():
        states = entry["states"]
        if "CONFIRMED" in states or "REVERSED" in states:
            outcome = "CONFIRMED"
        elif states == {"FAILED"}:
            outcome = "FAILED"
        elif not states and not entry["accepted_2xx"]:
            outcome = "FAILED"
        else:
            outcome = "PENDING"
        outcomes[ref] = {
            **entry,
            "txn_ids": sorted(entry["txn_ids"]),
            "states": sorted(states),
            "outcome": outcome,
        }
    return outcomes
