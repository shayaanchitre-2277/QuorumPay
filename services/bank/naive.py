"""Naive baseline bank apply logic (MODE=naive).

Per BLUEPRINT Section 4:
- Keeps SQLite WAL, synchronous=FULL, busy_timeout=10000, and atomic balance check.
- Applies every incoming message directly without ops deduplication or UNIQUE posting guard.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from common.audit import append_audit
from common.db import init_schema, utc_now_iso, write_tx
from services.bank.ledger import CLEARING_ACCOUNT_ID

SCHEMA_NAIVE_PATH = Path(__file__).with_name("schema_naive.sql")


def init_bank_naive_db(conn: sqlite3.Connection) -> None:
    """Apply baseline bank schema without deduplication constraints."""
    init_schema(conn, SCHEMA_NAIVE_PATH)


def apply_naive(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    side: str,
    account_id: str,
    amount_paise: int,
) -> dict[str, Any]:
    """Atomically check/update balance and post double-entry pair WITHOUT dedup."""
    now = utc_now_iso()
    with write_tx(conn):
        if side == "DEBIT":
            cur = conn.execute(
                """
                UPDATE accounts
                SET balance_paise = balance_paise - ?, version = version + 1
                WHERE account_id = ?
                  AND status = 'ACTIVE'
                  AND balance_paise - held_paise >= ?
                """,
                (amount_paise, account_id, amount_paise),
            )
            if cur.rowcount != 1:
                acct = conn.execute(
                    "SELECT status FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
                if acct is None:
                    reason = "account_not_found"
                elif str(acct["status"]) != "ACTIVE":
                    reason = "account_inactive"
                else:
                    reason = "insufficient_funds"
                append_audit(
                    conn,
                    txn_id=txn_id,
                    event="NAIVE_APPLY_REJECTED",
                    detail={
                        "side": side,
                        "account_id": account_id,
                        "amount_paise": amount_paise,
                        "reason": reason,
                    },
                    ts=now,
                )
                return {
                    "txn_id": txn_id,
                    "side": side,
                    "account_id": account_id,
                    "status": "REJECTED",
                    "reason": reason,
                }
            delta = -amount_paise
            clearing_delta = amount_paise
        elif side == "CREDIT":
            cur = conn.execute(
                """
                UPDATE accounts
                SET balance_paise = balance_paise + ?, version = version + 1
                WHERE account_id = ?
                  AND status = 'ACTIVE'
                """,
                (amount_paise, account_id),
            )
            if cur.rowcount != 1:
                acct = conn.execute(
                    "SELECT status FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
                reason = "account_not_found" if acct is None else "account_inactive"
                append_audit(
                    conn,
                    txn_id=txn_id,
                    event="NAIVE_APPLY_REJECTED",
                    detail={
                        "side": side,
                        "account_id": account_id,
                        "amount_paise": amount_paise,
                        "reason": reason,
                    },
                    ts=now,
                )
                return {
                    "txn_id": txn_id,
                    "side": side,
                    "account_id": account_id,
                    "status": "REJECTED",
                    "reason": reason,
                }
            delta = amount_paise
            clearing_delta = -amount_paise
        else:
            raise ValueError(f"invalid side: {side}")

        conn.execute(
            """
            UPDATE accounts
            SET balance_paise = balance_paise + ?, version = version + 1
            WHERE account_id = ?
            """,
            (clearing_delta, CLEARING_ACCOUNT_ID),
        )
        conn.execute(
            "INSERT INTO ledger_entries(txn_id, account_id, amount_paise, created_at) "
            "VALUES (?, ?, ?, ?)",
            (txn_id, account_id, delta, now),
        )
        conn.execute(
            "INSERT INTO ledger_entries(txn_id, account_id, amount_paise, created_at) "
            "VALUES (?, ?, ?, ?)",
            (txn_id, CLEARING_ACCOUNT_ID, clearing_delta, now),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="NAIVE_APPLY",
            detail={
                "side": side,
                "account_id": account_id,
                "amount_paise": amount_paise,
                "delta_paise": delta,
            },
            ts=now,
        )
        bal = int(
            conn.execute(
                "SELECT balance_paise FROM accounts WHERE account_id = ?",
                (account_id,),
            ).fetchone()[0]
        )
        return {
            "txn_id": txn_id,
            "side": side,
            "account_id": account_id,
            "status": "APPLIED",
            "balance_paise": bal,
        }
