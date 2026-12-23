"""Atomic holds, double-entry postings, tombstones, and read/snapshot logic."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from common.audit import append_audit, verify_chain
from common.db import init_schema, utc_now_iso, write_tx

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
CLEARING_ACCOUNT_ID = "CLEARING"
TOMBSTONE_ACCOUNT_ID = "__TOMBSTONE__"

DEFAULT_CUSTOMER_OPENING_PAISE = 1_000_000  # ₹10,000.00
DEFAULT_MERCHANT_OPENING_PAISE = 0


class BankConflictError(Exception):
    """Raised when an operation conflicts with durable op state (maps to HTTP 409)."""

    def __init__(self, message: str, *, code: str = "conflict") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def init_bank_db(conn: sqlite3.Connection) -> None:
    """Apply resilient bank schema idempotently."""
    init_schema(conn, SCHEMA_PATH)


def default_seed_accounts(role: str) -> list[dict[str, Any]]:
    """Return deterministic fictional seed accounts for *role*."""
    role_upper = role.upper()
    if role_upper == "ISSUER":
        accounts = [
            {
                "account_id": f"cust-{i:02d}",
                "type": "CUSTOMER",
                "opening_paise": DEFAULT_CUSTOMER_OPENING_PAISE,
                "status": "ACTIVE",
            }
            for i in range(1, 21)
        ]
    elif role_upper == "ACQUIRER":
        accounts = [
            {
                "account_id": f"merch-{i:02d}",
                "type": "MERCHANT",
                "opening_paise": DEFAULT_MERCHANT_OPENING_PAISE,
                "status": "ACTIVE",
            }
            for i in range(1, 6)
        ]
    else:
        accounts = []
    accounts.append(
        {
            "account_id": CLEARING_ACCOUNT_ID,
            "type": "CLEARING",
            "opening_paise": 0,
            "status": "ACTIVE",
        }
    )
    return accounts


def _account_balances(
    conn: sqlite3.Connection, account_id: str
) -> tuple[int | None, int | None, int | None]:
    row = conn.execute(
        "SELECT balance_paise, held_paise FROM accounts WHERE account_id = ?",
        (account_id,),
    ).fetchone()
    if row is None:
        return None, None, None
    bal = int(row["balance_paise"])
    held = int(row["held_paise"])
    return bal, held, bal - held


def _is_tombstone(row: sqlite3.Row) -> bool:
    return (
        str(row["status"]) == "ABORTED"
        and str(row["request_hash"]) == ""
        and str(row["account_id"]) == TOMBSTONE_ACCOUNT_ID
    )


def seed_accounts(
    conn: sqlite3.Connection, accounts: list[dict[str, Any]]
) -> tuple[int, int]:
    """Idempotently insert seed accounts and guarantee CLEARING exists."""
    specs = list(accounts)
    if not any(spec["account_id"] == CLEARING_ACCOUNT_ID for spec in specs):
        specs.append(
            {
                "account_id": CLEARING_ACCOUNT_ID,
                "type": "CLEARING",
                "opening_paise": 0,
                "status": "ACTIVE",
            }
        )

    inserted = 0
    with write_tx(conn):
        for spec in specs:
            opening = int(spec["opening_paise"])
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO accounts(
                  account_id, type, opening_paise, balance_paise, held_paise, status, version
                )
                VALUES (?, ?, ?, ?, 0, ?, 0)
                """,
                (
                    spec["account_id"],
                    spec["type"],
                    opening,
                    opening,
                    spec.get("status", "ACTIVE"),
                ),
            )
            inserted += cur.rowcount

        if inserted > 0:
            append_audit(
                conn,
                event="SEED",
                detail={"inserted": inserted, "requested": len(specs)},
            )
        total = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])

    return inserted, total


def prepare(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    side: str,
    account_id: str,
    amount_paise: int,
    request_hash: str,
) -> dict[str, Any]:
    """Idempotent prepare: place atomic hold (DEBIT) or validate account (CREDIT)."""
    now = utc_now_iso()
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM ops WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if existing is not None:
            if _is_tombstone(existing):
                _, held, avail = _account_balances(conn, account_id)
                return {
                    "txn_id": txn_id,
                    "side": side,
                    "account_id": account_id,
                    "status": "ABORTED",
                    "reason": "tombstoned_by_prior_abort",
                    "replayed": True,
                    "held_paise": held,
                    "available_paise": avail,
                }
            if (
                str(existing["request_hash"]) != request_hash
                or str(existing["side"]) != side
                or str(existing["account_id"]) != account_id
                or int(existing["amount_paise"]) != amount_paise
            ):
                raise BankConflictError(
                    f"prepare payload mismatch for txn_id={txn_id}",
                    code="request_hash_mismatch",
                )
            _, held, avail = _account_balances(conn, str(existing["account_id"]))
            return {
                "txn_id": txn_id,
                "side": str(existing["side"]),
                "account_id": str(existing["account_id"]),
                "status": str(existing["status"]),
                "reason": existing["reason"],
                "replayed": True,
                "held_paise": held,
                "available_paise": avail,
            }

        reason: str | None = None
        if account_id == CLEARING_ACCOUNT_ID:
            status = "REJECTED"
            reason = "clearing_account_not_allowed"
        elif side == "DEBIT":
            cur = conn.execute(
                """
                UPDATE accounts
                SET held_paise = held_paise + ?, version = version + 1
                WHERE account_id = ?
                  AND status = 'ACTIVE'
                  AND balance_paise - held_paise >= ?
                """,
                (amount_paise, account_id, amount_paise),
            )
            if cur.rowcount == 1:
                status = "PREPARED"
            else:
                status = "REJECTED"
                acct = conn.execute(
                    "SELECT status FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
                if acct is None:
                    reason = "account_not_found"
                elif str(acct["status"]) != "ACTIVE":
                    reason = "account_inactive"
                else:
                    reason = "insufficient_funds"
        elif side == "CREDIT":
            acct = conn.execute(
                "SELECT status FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
            if acct is None:
                status = "REJECTED"
                reason = "account_not_found"
            elif str(acct["status"]) != "ACTIVE":
                status = "REJECTED"
                reason = "account_inactive"
            else:
                status = "PREPARED"
        else:
            raise ValueError(f"invalid side: {side}")

        conn.execute(
            """
            INSERT INTO ops(
              txn_id, side, account_id, amount_paise, request_hash, status, reason, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (txn_id, side, account_id, amount_paise, request_hash, status, reason, now),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="PREPARE",
            detail={
                "side": side,
                "account_id": account_id,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
                "status": status,
                "reason": reason,
            },
            ts=now,
        )
        _, held, avail = _account_balances(conn, account_id)
        return {
            "txn_id": txn_id,
            "side": side,
            "account_id": account_id,
            "status": status,
            "reason": reason,
            "replayed": False,
            "held_paise": held,
            "available_paise": avail,
        }


def commit(conn: sqlite3.Connection, *, txn_id: str) -> dict[str, Any]:
    """Commit a PREPARED op with balanced double-entry ledger postings."""
    now = utc_now_iso()
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM ops WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if existing is None:
            raise BankConflictError(
                f"commit conflict: missing op for txn_id={txn_id}",
                code="op_missing",
            )

        op_status = str(existing["status"])
        account_id = str(existing["account_id"])
        side = str(existing["side"])
        amount_paise = int(existing["amount_paise"])

        if op_status == "COMMITTED":
            bal, held, _ = _account_balances(conn, account_id)
            return {
                "txn_id": txn_id,
                "status": "COMMITTED",
                "already_committed": True,
                "balance_paise": bal,
                "held_paise": held,
            }

        if op_status != "PREPARED":
            raise BankConflictError(
                f"commit conflict: op is {op_status} for txn_id={txn_id}",
                code=f"op_{op_status.lower()}",
            )

        clearing_row = conn.execute(
            "SELECT account_id FROM accounts WHERE account_id = ?",
            (CLEARING_ACCOUNT_ID,),
        ).fetchone()
        if clearing_row is None:
            raise BankConflictError(
                "CLEARING account is missing; seed bank before committing",
                code="clearing_missing",
            )

        if side == "DEBIT":
            delta = -amount_paise
            clearing_delta = amount_paise
            cur = conn.execute(
                """
                UPDATE accounts
                SET balance_paise = balance_paise - ?,
                    held_paise = held_paise - ?,
                    version = version + 1
                WHERE account_id = ?
                  AND held_paise >= ?
                """,
                (amount_paise, amount_paise, account_id, amount_paise),
            )
            if cur.rowcount != 1:
                raise BankConflictError(
                    f"commit conflict: insufficient hold for txn_id={txn_id}",
                    code="hold_mismatch",
                )
        else:
            delta = amount_paise
            clearing_delta = -amount_paise
            cur = conn.execute(
                """
                UPDATE accounts
                SET balance_paise = balance_paise + ?,
                    version = version + 1
                WHERE account_id = ?
                """,
                (amount_paise, account_id),
            )
            if cur.rowcount != 1:
                raise BankConflictError(
                    f"commit conflict: missing account {account_id}",
                    code="account_missing",
                )

        conn.execute(
            """
            UPDATE accounts
            SET balance_paise = balance_paise + ?,
                version = version + 1
            WHERE account_id = ?
            """,
            (clearing_delta, CLEARING_ACCOUNT_ID),
        )

        # Double-entry pair: customer/merchant posting + offsetting CLEARING contra-entry.
        conn.execute(
            """
            INSERT INTO ledger_entries(txn_id, account_id, amount_paise, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (txn_id, account_id, delta, now),
        )
        conn.execute(
            """
            INSERT INTO ledger_entries(txn_id, account_id, amount_paise, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (txn_id, CLEARING_ACCOUNT_ID, clearing_delta, now),
        )

        conn.execute(
            """
            UPDATE ops
            SET status = 'COMMITTED', updated_at = ?
            WHERE txn_id = ? AND status = 'PREPARED'
            """,
            (now, txn_id),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="COMMIT",
            detail={
                "side": side,
                "account_id": account_id,
                "amount_paise": amount_paise,
                "delta_paise": delta,
                "clearing_delta_paise": clearing_delta,
            },
            ts=now,
        )
        bal, held, _ = _account_balances(conn, account_id)
        return {
            "txn_id": txn_id,
            "status": "COMMITTED",
            "already_committed": False,
            "balance_paise": bal,
            "held_paise": held,
        }


def abort(
    conn: sqlite3.Connection, *, txn_id: str, reason: str | None = None
) -> dict[str, Any]:
    """Abort a PREPARED op, insert an ABORTED tombstone if missing, or ack idempotently."""
    now = utc_now_iso()
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM ops WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if existing is None:
            abort_reason = reason or "abort_before_prepare"
            conn.execute(
                """
                INSERT INTO ops(
                  txn_id, side, account_id, amount_paise, request_hash, status, reason, updated_at
                )
                VALUES (?, 'DEBIT', ?, 0, '', 'ABORTED', ?, ?)
                """,
                (txn_id, TOMBSTONE_ACCOUNT_ID, abort_reason, now),
            )
            append_audit(
                conn,
                txn_id=txn_id,
                event="ABORT_TOMBSTONE",
                detail={"reason": abort_reason},
                ts=now,
            )
            return {
                "txn_id": txn_id,
                "status": "ABORTED",
                "tombstoned": True,
                "already_final": False,
                "held_paise": None,
            }

        op_status = str(existing["status"])
        account_id = str(existing["account_id"])
        side = str(existing["side"])
        amount_paise = int(existing["amount_paise"])

        if op_status == "COMMITTED":
            raise BankConflictError(
                f"abort conflict: op already COMMITTED for txn_id={txn_id}",
                code="op_committed",
            )

        if op_status in ("ABORTED", "REJECTED"):
            _, held, _ = _account_balances(conn, account_id)
            return {
                "txn_id": txn_id,
                "status": op_status,
                "tombstoned": False,
                "already_final": True,
                "held_paise": held,
            }

        if side == "DEBIT":
            cur = conn.execute(
                """
                UPDATE accounts
                SET held_paise = held_paise - ?, version = version + 1
                WHERE account_id = ? AND held_paise >= ?
                """,
                (amount_paise, account_id, amount_paise),
            )
            if cur.rowcount != 1:
                raise BankConflictError(
                    f"abort conflict: hold underflow for txn_id={txn_id}",
                    code="hold_mismatch",
                )

        abort_reason = reason if reason is not None else existing["reason"]
        conn.execute(
            """
            UPDATE ops
            SET status = 'ABORTED', reason = ?, updated_at = ?
            WHERE txn_id = ? AND status = 'PREPARED'
            """,
            (abort_reason, now, txn_id),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="ABORT",
            detail={
                "side": side,
                "account_id": account_id,
                "amount_paise": amount_paise,
                "reason": abort_reason,
            },
            ts=now,
        )
        _, held, _ = _account_balances(conn, account_id)
        return {
            "txn_id": txn_id,
            "status": "ABORTED",
            "tombstoned": False,
            "already_final": False,
            "held_paise": held,
        }


def force_abort(
    conn: sqlite3.Connection, *, txn_id: str, reason: str = "chaos_force_abort"
) -> dict[str, Any]:
    """SIMULATION ONLY: force a PREPARED op to ABORTED and release debit hold."""
    now = utc_now_iso()
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM ops WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if existing is None:
            raise BankConflictError(
                f"force-abort conflict: missing op for txn_id={txn_id}",
                code="op_missing",
            )
        op_status = str(existing["status"])
        if op_status != "PREPARED":
            raise BankConflictError(
                f"force-abort conflict: op is {op_status} for txn_id={txn_id}",
                code=f"op_{op_status.lower()}",
            )

        side = str(existing["side"])
        account_id = str(existing["account_id"])
        amount_paise = int(existing["amount_paise"])

        if side == "DEBIT":
            cur = conn.execute(
                """
                UPDATE accounts
                SET held_paise = held_paise - ?, version = version + 1
                WHERE account_id = ? AND held_paise >= ?
                """,
                (amount_paise, account_id, amount_paise),
            )
            if cur.rowcount != 1:
                raise BankConflictError(
                    f"force-abort conflict: hold underflow for txn_id={txn_id}",
                    code="hold_mismatch",
                )

        conn.execute(
            """
            UPDATE ops
            SET status = 'ABORTED', reason = ?, updated_at = ?
            WHERE txn_id = ? AND status = 'PREPARED'
            """,
            (reason, now, txn_id),
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="CHAOS_FORCE_ABORT",
            detail={
                "side": side,
                "account_id": account_id,
                "amount_paise": amount_paise,
                "reason": reason,
            },
            ts=now,
        )
        _, held, _ = _account_balances(conn, account_id)
        return {
            "simulation_only": True,
            "txn_id": txn_id,
            "status": "ABORTED",
            "side": side,
            "account_id": account_id,
            "held_paise": held,
        }


def list_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT account_id, type, opening_paise, balance_paise, held_paise, status, version "
        "FROM accounts ORDER BY account_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def list_ops(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT txn_id, side, account_id, amount_paise, request_hash, status, reason, updated_at "
        "FROM ops ORDER BY updated_at ASC, txn_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def list_ledger_entries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT entry_id, txn_id, account_id, amount_paise, created_at "
        "FROM ledger_entries ORDER BY entry_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def list_audit_log(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, ts, txn_id, event, detail, prev_hash, hash "
        "FROM audit_log ORDER BY seq ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def get_audit_report(conn: sqlite3.Connection) -> dict[str, Any]:
    entries = list_audit_log(conn)
    valid, count, head_seq, head_hash, error = verify_chain(conn)
    return {
        "entries": entries,
        "audit_chain": {
            "valid": valid,
            "count": count,
            "head_seq": head_seq,
            "head_hash": head_hash,
            "error": error,
        },
    }


def get_snapshot(
    conn: sqlite3.Connection, *, node_name: str, node_role: str
) -> dict[str, Any]:
    accounts = list_accounts(conn)
    ops = list_ops(conn)
    entries = list_ledger_entries(conn)
    valid, count, head_seq, head_hash, error = verify_chain(conn)
    ledger_sum = sum(int(e["amount_paise"]) for e in entries)
    return {
        "node": node_name,
        "role": node_role,
        "taken_at": utc_now_iso(),
        "accounts": accounts,
        "ops": ops,
        "ledger_entries": entries,
        "audit_chain": {
            "valid": valid,
            "count": count,
            "head_seq": head_seq,
            "head_hash": head_hash,
            "error": error,
        },
        "head_seq": head_seq,
        "head_hash": head_hash,
        "ledger_sum_paise": ledger_sum,
    }
