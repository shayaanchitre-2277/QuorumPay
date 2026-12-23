"""Naive baseline switch payment path (MODE=naive).

Per BLUEPRINT Section 4:
- Ignores Idempotency-Key and creates a fresh txn_id per call (stores client_ref for measurement).
- Uses direct HTTP calls with up to 3 in-memory retries (no durable outbox).
- Marks CONFIRMED if both calls return OK/APPLIED, otherwise FAILED with no compensation.
- Routes through chaos proxy with identical timeout (2.0s) and headers as resilient mode.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from typing import Any

import httpx

from common.audit import append_audit
from common.db import utc_now_iso, write_tx
from services.switch import lifecycle

NAIVE_MAX_RETRIES = 3  # 1 initial + 3 in-memory retries = 4 attempts max
NAIVE_RETRY_DELAYS = (0.25, 0.5, 1.0)
NAIVE_TIMEOUT_SECONDS = 2.0

NAIVE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS transactions(
  txn_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'PAYMENT',
  original_txn_id TEXT,
  client_id TEXT NOT NULL,
  client_ref TEXT,
  debit_node TEXT NOT NULL,
  debit_account TEXT NOT NULL,
  credit_node TEXT NOT NULL,
  credit_account TEXT NOT NULL,
  amount_paise INTEGER NOT NULL,
  state TEXT NOT NULL,
  decision TEXT,
  debit_vote TEXT,
  credit_vote TEXT,
  debit_ack INTEGER NOT NULL DEFAULT 0,
  credit_ack INTEGER NOT NULL DEFAULT 0,
  sent_any INTEGER NOT NULL DEFAULT 1,
  review_status TEXT NOT NULL DEFAULT 'NONE',
  fail_reason TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  deadline_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys(
  client_id TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  txn_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(client_id, idem_key)
);

CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT NOT NULL,
  target TEXT NOT NULL,
  verb TEXT NOT NULL,
  payload TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  status TEXT NOT NULL,
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  txn_id TEXT,
  event TEXT NOT NULL,
  detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL UNIQUE
);
"""


def init_switch_naive_db(conn: sqlite3.Connection) -> None:
    conn.executescript(NAIVE_SCHEMA_SQL)


async def _call_naive_leg(
    client: httpx.AsyncClient,
    *,
    proxy_base_url: str | None,
    target_urls: dict[str, str],
    target: str,
    side: str,
    txn_id: str,
    account_id: str,
    amount_paise: int,
    client_ref: str,
) -> tuple[bool, str | None]:
    if proxy_base_url:
        url = f"{proxy_base_url.rstrip('/')}/to/{target}/internal/naive/apply"
    else:
        url = f"{target_urls[target].rstrip('/')}/internal/naive/apply"

    payload = {
        "txn_id": txn_id,
        "side": side,
        "account_id": account_id,
        "amount_paise": amount_paise,
    }
    last_err: str | None = None
    for attempt in range(1, NAIVE_MAX_RETRIES + 2):
        headers = {
            "X-Source": "switch",
            "X-Leg": side,
            "X-Client-Ref": client_ref,
            "X-Attempt": str(attempt),
        }
        try:
            resp = await client.post(
                url,
                json=payload,
                headers=headers,
                timeout=NAIVE_TIMEOUT_SECONDS,
            )
            if resp.status_code == 200:
                body = resp.json()
                if body.get("status") == "APPLIED":
                    return True, None
                # Definitive business rejection (e.g., insufficient_funds) -> no retry.
                return False, str(body.get("reason") or body.get("status"))
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"

        if attempt <= NAIVE_MAX_RETRIES:
            await asyncio.sleep(NAIVE_RETRY_DELAYS[attempt - 1])

    return False, last_err or "unknown_error"


async def process_naive_payment(
    conn: sqlite3.Connection,
    *,
    debit_node: str,
    debit_account: str,
    credit_node: str,
    credit_account: str,
    amount_paise: int,
    client_id: str,
    client_ref: str | None,
    proxy_base_url: str | None,
    target_urls: dict[str, str],
) -> dict[str, Any]:
    """Execute a naive payment ignoring Idempotency-Key and with no compensation."""
    txn_id = str(uuid.uuid4())
    now = utc_now_iso()
    deadline_at = lifecycle.iso_after(10.0)
    ref_str = client_ref or ""

    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO transactions(
              txn_id, kind, original_txn_id, client_id, client_ref,
              debit_node, debit_account, credit_node, credit_account,
              amount_paise, state, decision, debit_vote, credit_vote,
              debit_ack, credit_ack, sent_any, review_status, fail_reason,
              version, deadline_at, created_at, updated_at
            )
            VALUES (?, 'PAYMENT', NULL, ?, ?, ?, ?, ?, ?, ?, 'PENDING', NULL, NULL, NULL,
                    0, 0, 1, 'NONE', NULL, 0, ?, ?, ?)
            """,
            (
                txn_id,
                client_id,
                client_ref,
                debit_node,
                debit_account,
                credit_node,
                credit_account,
                amount_paise,
                deadline_at,
                now,
                now,
            ),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="NAIVE_ACCEPTED",
            detail={"client_ref": client_ref, "amount_paise": amount_paise},
            ts=now,
        )

    async with httpx.AsyncClient(timeout=NAIVE_TIMEOUT_SECONDS) as client:
        debit_ok, debit_err = await _call_naive_leg(
            client,
            proxy_base_url=proxy_base_url,
            target_urls=target_urls,
            target=debit_node,
            side="DEBIT",
            txn_id=txn_id,
            account_id=debit_account,
            amount_paise=amount_paise,
            client_ref=ref_str,
        )
        credit_ok = False
        credit_err: str | None = None
        if debit_ok:
            credit_ok, credit_err = await _call_naive_leg(
                client,
                proxy_base_url=proxy_base_url,
                target_urls=target_urls,
                target=credit_node,
                side="CREDIT",
                txn_id=txn_id,
                account_id=credit_account,
                amount_paise=amount_paise,
                client_ref=ref_str,
            )

    done_at = utc_now_iso()
    final_state = "CONFIRMED" if (debit_ok and credit_ok) else "FAILED"
    decision = "COMMIT" if (debit_ok and credit_ok) else "ABORT"
    fail_reason = None if (debit_ok and credit_ok) else (debit_err or credit_err)

    with write_tx(conn):
        conn.execute(
            """
            UPDATE transactions
            SET state = ?, decision = ?, debit_ack = ?, credit_ack = ?,
                fail_reason = ?, version = version + 1, updated_at = ?
            WHERE txn_id = ?
            """,
            (
                final_state,
                decision,
                1 if debit_ok else 0,
                1 if credit_ok else 0,
                fail_reason,
                done_at,
                txn_id,
            ),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event=f"NAIVE_{final_state}",
            detail={
                "debit_ok": debit_ok,
                "credit_ok": credit_ok,
                "fail_reason": fail_reason,
            },
            ts=done_at,
        )
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert row is not None
        return lifecycle.format_payment(row)
