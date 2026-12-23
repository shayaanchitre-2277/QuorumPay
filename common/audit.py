"""Tamper-evident SHA-256 hash-chained audit log helpers."""

from __future__ import annotations

import sqlite3
from typing import Any

from common.db import utc_now_iso
from common.hashing import canonical_json, sha256_hex

GENESIS_HASH = "0" * 64


def compute_entry_hash(
    prev_hash: str,
    ts: str,
    txn_id: str | None,
    event: str,
    detail: str,
) -> str:
    """Compute SHA256(prev_hash + canonical_json(ts, txn_id, event, detail))."""
    payload = canonical_json(
        {
            "ts": ts,
            "txn_id": txn_id,
            "event": event,
            "detail": detail,
        }
    )
    return sha256_hex(prev_hash + payload)


def append_audit(
    conn: sqlite3.Connection,
    *,
    event: str,
    detail: str | dict[str, Any] = "",
    txn_id: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained row to ``audit_log``.

    Must be called inside an active ``write_tx(conn)`` so the audit record is
    committed atomically with the corresponding state transition.
    """
    row = conn.execute(
        "SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    prev_hash = str(row["hash"]) if row is not None else GENESIS_HASH
    timestamp = ts if ts is not None else utc_now_iso()
    detail_str = detail if isinstance(detail, str) else canonical_json(detail)
    entry_hash = compute_entry_hash(prev_hash, timestamp, txn_id, event, detail_str)

    cursor = conn.execute(
        """
        INSERT INTO audit_log(ts, txn_id, event, detail, prev_hash, hash)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (timestamp, txn_id, event, detail_str, prev_hash, entry_hash),
    )
    return {
        "seq": int(cursor.lastrowid),
        "ts": timestamp,
        "txn_id": txn_id,
        "event": event,
        "detail": detail_str,
        "prev_hash": prev_hash,
        "hash": entry_hash,
    }


def verify_chain(
    conn: sqlite3.Connection,
) -> tuple[bool, int, int, str, str | None]:
    """Verify integrity of ``audit_log`` hash chain.

    Returns ``(valid, count, head_seq, head_hash, error)``.
    """
    rows = conn.execute(
        "SELECT seq, ts, txn_id, event, detail, prev_hash, hash "
        "FROM audit_log ORDER BY seq ASC"
    ).fetchall()

    expected_prev = GENESIS_HASH
    count = 0
    head_seq = 0
    head_hash = GENESIS_HASH

    for row in rows:
        seq = int(row["seq"])
        prev_hash = str(row["prev_hash"])
        recorded_hash = str(row["hash"])
        if prev_hash != expected_prev:
            return (
                False,
                count,
                head_seq,
                head_hash,
                f"seq {seq}: prev_hash mismatch (expected {expected_prev}, got {prev_hash})",
            )
        expected_hash = compute_entry_hash(
            prev_hash,
            str(row["ts"]),
            str(row["txn_id"]) if row["txn_id"] is not None else None,
            str(row["event"]),
            str(row["detail"]),
        )
        if recorded_hash != expected_hash:
            return (
                False,
                count,
                head_seq,
                head_hash,
                f"seq {seq}: hash mismatch (expected {expected_hash}, got {recorded_hash})",
            )
        expected_prev = recorded_hash
        head_seq = seq
        head_hash = recorded_hash
        count += 1

    return (True, count, head_seq, head_hash, None)
