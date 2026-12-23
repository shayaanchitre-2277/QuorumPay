"""Shared pytest fixtures and helpers for live payrecon integration tests."""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Callable, Iterator

import httpx
import pytest

from scripts.verify_invariants import verify_all

SWITCH_URL = os.environ.get("SWITCH_URL", "http://switch:8001").rstrip("/")
ISSUER_URL = os.environ.get("ISSUER_URL", "http://issuer:8002").rstrip("/")
ACQUIRER_URL = os.environ.get("ACQUIRER_URL", "http://acquirer:8003").rstrip("/")
CHAOS_URL = os.environ.get("CHAOS_URL", "http://chaos:8100").rstrip("/")

SWITCH_CTRL = os.environ.get("SWITCH_CONTROL_URL", "http://switch:9001").rstrip("/")
ISSUER_CTRL = os.environ.get("ISSUER_CONTROL_URL", "http://issuer:9002").rstrip("/")
ACQUIRER_CTRL = os.environ.get("ACQUIRER_CONTROL_URL", "http://acquirer:9003").rstrip("/")

SWITCH_DB = os.environ.get("SWITCH_DB_PATH", "/data/switch/switch.db")
ISSUER_DB = os.environ.get("ISSUER_DB_PATH", "/data/issuer/issuer.db")
ACQUIRER_DB = os.environ.get("ACQUIRER_DB_PATH", "/data/acquirer/acquirer.db")


def ensure_nodes_up(timeout: float = 20.0) -> None:
    """Start any stopped supervised node and wait until all health checks pass."""
    for ctrl in (SWITCH_CTRL, ISSUER_CTRL, ACQUIRER_CTRL):
        st = httpx.get(f"{ctrl}/status", timeout=5.0).json()
        if not st["running"]:
            r = httpx.post(f"{ctrl}/start", timeout=15.0)
            assert r.status_code == 200 and r.json()["running"] is True
    deadline = time.monotonic() + timeout
    for url in (SWITCH_URL, ISSUER_URL, ACQUIRER_URL, CHAOS_URL):
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/health", timeout=2.0).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        else:
            raise AssertionError(f"Service {url} did not become healthy")


def clear_chaos() -> None:
    httpx.post(f"{CHAOS_URL}/rules/clear", timeout=5.0).raise_for_status()
    httpx.post(f"{CHAOS_URL}/schedule/clear", timeout=5.0).raise_for_status()
    httpx.post(f"{CHAOS_URL}/events/clear", timeout=5.0).raise_for_status()


def seed_account_pair(
    prefix: str = "acct", opening_paise: int = 100_000
) -> tuple[str, str]:
    """Seed a fresh isolated customer/merchant pair on live issuer and acquirer."""
    suffix = uuid.uuid4().hex[:8]
    cust_id = f"{prefix}-c-{suffix}"
    merch_id = f"{prefix}-m-{suffix}"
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
    ri.raise_for_status()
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
    ra.raise_for_status()
    return cust_id, merch_id


def wait_for_txn_state(
    txn_id: str,
    target_states: str | set[str],
    *,
    timeout: float = 30.0,
    interval: float = 0.15,
) -> dict[str, Any]:
    targets = {target_states} if isinstance(target_states, str) else set(target_states)
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = httpx.get(f"{SWITCH_URL}/payments/{txn_id}", timeout=5.0)
        if r.status_code == 200:
            last = r.json()
            if last["state"] in targets:
                return last
        time.sleep(interval)
    raise AssertionError(
        f"txn {txn_id} did not reach {sorted(targets)} within {timeout}s; last={last}"
    )


def assert_invariants_ok() -> dict[str, Any]:
    report = verify_all(
        switch_db=SWITCH_DB,
        issuer_db=ISSUER_DB,
        acquirer_db=ACQUIRER_DB,
    )
    assert report["ok"] is True, report
    return report


@pytest.fixture
def clean_chaos() -> Iterator[str]:
    """Ensure live chaos proxy has clean rules/schedule/events before and after test."""
    ensure_nodes_up()
    clear_chaos()
    try:
        yield CHAOS_URL
    finally:
        clear_chaos()


@pytest.fixture
def make_account_pair() -> Callable[..., tuple[str, str]]:
    """Factory fixture creating fresh isolated customer/merchant accounts."""
    return seed_account_pair


@pytest.fixture
def check_invariants() -> Callable[[], dict[str, Any]]:
    """Fixture returning independent read-only invariant checker."""
    return assert_invariants_ok
