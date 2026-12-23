"""Switch transaction lifecycle, idempotency, guarded transitions, and outbox ops."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from common.audit import append_audit, verify_chain
from common.db import init_schema, utc_now_iso, write_tx
from common.hashing import canonical_json, compute_request_hash

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DEFAULT_DEADLINE_SECONDS = 10.0

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "INITIATED": {"PENDING", "FAILED"},
    "PENDING": {"CONFIRMED", "FAILED"},
    "CONFIRMED": {"REVERSED"},
    "FAILED": set(),
    "REVERSED": set(),
}


class IdempotencyConflictError(Exception):
    """Same (client_id, idem_key) reused with a different request_hash (HTTP 422)."""


class IllegalTransitionError(Exception):
    """Invalid state transition or optimistic lock conflict (HTTP 409)."""


class NotFoundError(Exception):
    """Requested resource does not exist (HTTP 404)."""


def init_switch_db(conn: sqlite3.Connection) -> None:
    """Apply switch schema idempotently."""
    init_schema(conn, SCHEMA_PATH)


def iso_after(seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.isoformat().replace("+00:00", "Z")


def format_payment(row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a transaction row for public API responses.

    ``settled`` means *currently settled and unreversed* (strictly ``True`` only
    when ``state == 'CONFIRMED'``). A ``PENDING`` row with ``decision == 'COMMIT'``
    must return ``settled=False``, and a ``REVERSED`` row returns
    ``settled=False, reversed=True, terminal=True``. Clients must check
    ``state``/``terminal``/``reversed`` and reuse ``Idempotency-Key`` on retries.
    """
    state = str(row["state"])
    return {
        "txn_id": str(row["txn_id"]),
        "kind": str(row["kind"]),
        "state": state,
        "settled": state == "CONFIRMED",
        "reversed": state == "REVERSED",
        "terminal": state in ("CONFIRMED", "FAILED", "REVERSED"),
        "decision": row["decision"],
        "debit_node": str(row["debit_node"]),
        "debit_account": str(row["debit_account"]),
        "credit_node": str(row["credit_node"]),
        "credit_account": str(row["credit_account"]),
        "amount_paise": int(row["amount_paise"]),
        "review_status": str(row["review_status"]),
        "fail_reason": row["fail_reason"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _check_legal_transition(old_state: str, new_state: str) -> None:
    if old_state == new_state:
        return
    if new_state not in LEGAL_TRANSITIONS.get(old_state, set()):
        raise IllegalTransitionError(
            f"illegal state transition: {old_state} -> {new_state}"
        )


def _update_txn_locked(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    new_state: str | None = None,
    fields: dict[str, Any] | None = None,
    now: str | None = None,
) -> None:
    """Update a transaction row using optimistic locking (txn_id, state, version)."""
    old_state = str(row["state"])
    old_version = int(row["version"])
    txn_id = str(row["txn_id"])
    target_state = new_state if new_state is not None else old_state
    _check_legal_transition(old_state, target_state)

    updates: dict[str, Any] = dict(fields or {})
    updates["state"] = target_state
    updates["updated_at"] = now or utc_now_iso()

    set_parts = [f"{col} = ?" for col in updates]
    set_parts.append("version = version + 1")
    params = list(updates.values()) + [txn_id, old_state, old_version]

    cur = conn.execute(
        f"UPDATE transactions SET {', '.join(set_parts)} "
        f"WHERE txn_id = ? AND state = ? AND version = ?",
        params,
    )
    if cur.rowcount != 1:
        raise IllegalTransitionError(
            f"optimistic lock conflict for txn_id={txn_id} state={old_state} version={old_version}"
        )


def _enqueue_outbox(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    target: str,
    verb: str,
    payload: dict[str, Any],
    next_attempt_at: str,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO outbox(
          txn_id, target, verb, payload, attempts, next_attempt_at, status, last_error
        )
        VALUES (?, ?, ?, ?, 0, ?, 'PENDING', NULL)
        """,
        (txn_id, target, verb, canonical_json(payload), next_attempt_at),
    )


def create_payment(
    conn: sqlite3.Connection,
    *,
    kind: str = "PAYMENT",
    debit_node: str,
    debit_account: str,
    credit_node: str,
    credit_account: str,
    amount_paise: int,
    client_id: str,
    idem_key: str,
    client_ref: str | None = None,
    original_txn_id: str | None = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> tuple[dict[str, Any], bool]:
    """Accept a payment idempotently in one durable transaction.

    Returns ``(payment_dict, created)``.
    """
    if not idem_key:
        raise ValueError("Idempotency-Key must be non-empty")

    request_hash = compute_request_hash(
        kind=kind,
        debit_node=debit_node,
        debit_account=debit_account,
        credit_node=credit_node,
        credit_account=credit_account,
        amount_paise=amount_paise,
    )

    now = utc_now_iso()
    deadline_at = iso_after(deadline_seconds)

    with write_tx(conn):
        existing_key = conn.execute(
            "SELECT request_hash, txn_id FROM idempotency_keys "
            "WHERE client_id = ? AND idem_key = ?",
            (client_id, idem_key),
        ).fetchone()
        if existing_key is not None:
            if str(existing_key["request_hash"]) != request_hash:
                raise IdempotencyConflictError(
                    f"idempotency key '{idem_key}' already used with a different payload"
                )
            txn_row = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?",
                (str(existing_key["txn_id"]),),
            ).fetchone()
            assert txn_row is not None
            return format_payment(txn_row), False

        txn_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO transactions(
              txn_id, kind, original_txn_id, client_id, client_ref,
              debit_node, debit_account, credit_node, credit_account,
              amount_paise, state, decision, debit_vote, credit_vote,
              debit_ack, credit_ack, sent_any, review_status, fail_reason,
              version, deadline_at, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INITIATED', NULL, NULL, NULL,
                    0, 0, 0, 'NONE', NULL, 0, ?, ?, ?)
            """,
            (
                txn_id,
                kind,
                original_txn_id,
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
        conn.execute(
            """
            INSERT INTO idempotency_keys(client_id, idem_key, request_hash, txn_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (client_id, idem_key, request_hash, txn_id, now),
        )

        # Enqueue debit prepare first, credit prepare second.
        _enqueue_outbox(
            conn,
            txn_id=txn_id,
            target=debit_node,
            verb="prepare",
            payload={
                "txn_id": txn_id,
                "side": "DEBIT",
                "account_id": debit_account,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
            },
            next_attempt_at=now,
        )
        _enqueue_outbox(
            conn,
            txn_id=txn_id,
            target=credit_node,
            verb="prepare",
            payload={
                "txn_id": txn_id,
                "side": "CREDIT",
                "account_id": credit_account,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
            },
            next_attempt_at=now,
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="PAYMENT_ACCEPTED",
            detail={
                "kind": kind,
                "client_id": client_id,
                "idem_key": idem_key,
                "debit_node": debit_node,
                "debit_account": debit_account,
                "credit_node": credit_node,
                "credit_account": credit_account,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
            },
            ts=now,
        )
        txn_row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert txn_row is not None
        return format_payment(txn_row), True


def mark_dispatched(conn: sqlite3.Connection, txn_id: str) -> bool:
    """Transition ``INITIATED -> PENDING`` with ``sent_any=1`` before first send."""
    now = utc_now_iso()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            return False
        state = str(row["state"])
        if state == "INITIATED":
            _update_txn_locked(
                conn,
                row,
                new_state="PENDING",
                fields={"sent_any": 1},
                now=now,
            )
            append_audit(
                conn,
                txn_id=txn_id,
                event="TXN_DISPATCHED",
                detail={"from": "INITIATED", "to": "PENDING"},
                ts=now,
            )
            return True
        if state == "PENDING" and int(row["sent_any"]) == 0:
            _update_txn_locked(conn, row, fields={"sent_any": 1}, now=now)
            return True
        return state == "PENDING"


def _enqueue_abort_pair(conn: sqlite3.Connection, row: sqlite3.Row, *, reason: str, now: str) -> None:
    txn_id = str(row["txn_id"])
    conn.execute(
        """
        UPDATE outbox
        SET status = 'CANCELLED'
        WHERE txn_id = ? AND verb = 'prepare' AND status = 'PENDING'
        """,
        (txn_id,),
    )
    payload = {"txn_id": txn_id, "reason": reason}
    _enqueue_outbox(
        conn,
        txn_id=txn_id,
        target=str(row["debit_node"]),
        verb="abort",
        payload=payload,
        next_attempt_at=now,
    )
    _enqueue_outbox(
        conn,
        txn_id=txn_id,
        target=str(row["credit_node"]),
        verb="abort",
        payload=payload,
        next_attempt_at=now,
    )


def _enqueue_commit_pair(conn: sqlite3.Connection, row: sqlite3.Row, *, now: str) -> None:
    txn_id = str(row["txn_id"])
    payload = {"txn_id": txn_id}
    _enqueue_outbox(
        conn,
        txn_id=txn_id,
        target=str(row["debit_node"]),
        verb="commit",
        payload=payload,
        next_attempt_at=now,
    )
    _enqueue_outbox(
        conn,
        txn_id=txn_id,
        target=str(row["credit_node"]),
        verb="commit",
        payload=payload,
        next_attempt_at=now,
    )


def record_prepare_result(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    side: str,
    bank_status: str,
    reason: str | None = None,
    outbox_id: int | None = None,
) -> dict[str, Any]:
    """Process a bank prepare response (PREPARED/REJECTED/ABORTED/COMMITTED)."""
    now = utc_now_iso()
    with write_tx(conn):
        if outbox_id is not None:
            conn.execute(
                "UPDATE outbox SET status = 'DONE', last_error = NULL WHERE id = ?",
                (outbox_id,),
            )

        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")

        state = str(row["state"])
        decision = row["decision"]
        vote_col = "debit_vote" if side == "DEBIT" else "credit_vote"
        debit_vote = bank_status if side == "DEBIT" else row["debit_vote"]
        credit_vote = bank_status if side == "CREDIT" else row["credit_vote"]

        updates: dict[str, Any] = {vote_col: bank_status}
        audit_event = "PREPARE_VOTE"
        audit_detail: dict[str, Any] = {
            "side": side,
            "bank_status": bank_status,
            "reason": reason,
        }

        if decision is None:
            if bank_status in ("REJECTED", "ABORTED"):
                abort_reason = reason or f"{side.lower()}_{bank_status.lower()}"
                updates["decision"] = "ABORT"
                updates["fail_reason"] = abort_reason
                _update_txn_locked(conn, row, fields=updates, now=now)
                _enqueue_abort_pair(conn, row, reason=abort_reason, now=now)
                audit_event = "DECISION_ABORT"
                audit_detail["fail_reason"] = abort_reason
            elif (
                debit_vote in ("PREPARED", "COMMITTED")
                and credit_vote in ("PREPARED", "COMMITTED")
            ):
                updates["decision"] = "COMMIT"
                _update_txn_locked(conn, row, fields=updates, now=now)
                _enqueue_commit_pair(conn, row, now=now)
                audit_event = "DECISION_COMMIT"
            else:
                _update_txn_locked(conn, row, fields=updates, now=now)
        elif decision == "ABORT":
            # Decision already ABORT: treat late ABORTED/REJECTED/PREPARED as idempotent.
            if bank_status == "COMMITTED":
                updates["review_status"] = "UNRESOLVED_MANUAL_REVIEW"
                audit_event = "PREPARE_CONFLICT_AFTER_ABORT"
            if state in ("INITIATED", "PENDING"):
                _update_txn_locked(conn, row, fields=updates, now=now)
        elif decision == "COMMIT":
            if bank_status in ("REJECTED", "ABORTED"):
                updates["review_status"] = "UNRESOLVED_MANUAL_REVIEW"
                audit_event = "PREPARE_CONFLICT_AFTER_COMMIT"
            if state in ("INITIATED", "PENDING"):
                _update_txn_locked(conn, row, fields=updates, now=now)

        append_audit(
            conn,
            txn_id=txn_id,
            event=audit_event,
            detail=audit_detail,
            ts=now,
        )
        updated = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert updated is not None
        return format_payment(updated)


def record_final_ack(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    side: str,
    verb: str,
    outbox_id: int | None = None,
) -> dict[str, Any]:
    """Process a bank commit/abort HTTP 200 acknowledgement."""
    now = utc_now_iso()
    with write_tx(conn):
        if outbox_id is not None:
            conn.execute(
                "UPDATE outbox SET status = 'DONE', last_error = NULL WHERE id = ?",
                (outbox_id,),
            )

        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")

        state = str(row["state"])
        decision = row["decision"]
        if state in ("CONFIRMED", "FAILED", "REVERSED"):
            return format_payment(row)

        expected_decision = "COMMIT" if verb == "commit" else "ABORT"
        if decision != expected_decision:
            _update_txn_locked(
                conn,
                row,
                fields={"review_status": "UNRESOLVED_MANUAL_REVIEW"},
                now=now,
            )
            append_audit(
                conn,
                txn_id=txn_id,
                event="ACK_DECISION_MISMATCH",
                detail={"side": side, "verb": verb, "decision": decision},
                ts=now,
            )
            updated = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
            ).fetchone()
            assert updated is not None
            return format_payment(updated)

        debit_ack = 1 if side == "DEBIT" else int(row["debit_ack"])
        credit_ack = 1 if side == "CREDIT" else int(row["credit_ack"])
        updates: dict[str, Any] = {
            "debit_ack": debit_ack,
            "credit_ack": credit_ack,
        }

        new_state: str | None = None
        event = "COMMIT_ACK" if verb == "commit" else "ABORT_ACK"
        if debit_ack == 1 and credit_ack == 1 and state == "PENDING":
            if decision == "COMMIT":
                new_state = "CONFIRMED"
                event = "TXN_CONFIRMED"
            elif decision == "ABORT":
                new_state = "FAILED"
                event = "TXN_FAILED"

        _update_txn_locked(
            conn,
            row,
            new_state=new_state,
            fields=updates,
            now=now,
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event=event,
            detail={
                "side": side,
                "verb": verb,
                "debit_ack": debit_ack,
                "credit_ack": credit_ack,
                "new_state": new_state or state,
            },
            ts=now,
        )

        # Atomic reversal completion: when a REVERSAL reaches CONFIRMED,
        # transition its original PAYMENT CONFIRMED -> REVERSED in the SAME write_tx.
        if (
            new_state == "CONFIRMED"
            and str(row["kind"]) == "REVERSAL"
            and row["original_txn_id"] is not None
        ):
            orig_id = str(row["original_txn_id"])
            orig_row = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?", (orig_id,)
            ).fetchone()
            if orig_row is not None and str(orig_row["state"]) == "CONFIRMED":
                _update_txn_locked(
                    conn,
                    orig_row,
                    new_state="REVERSED",
                    fields={},
                    now=now,
                )
                append_audit(
                    conn,
                    txn_id=orig_id,
                    event="TXN_REVERSED",
                    detail={"reversal_txn_id": txn_id},
                    ts=now,
                )

        updated = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert updated is not None
        return format_payment(updated)


def record_conflict(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    verb: str,
    side: str,
    detail: str,
    outbox_id: int | None = None,
) -> dict[str, Any]:
    """Park the failing outbox message and flag transaction for manual review."""
    now = utc_now_iso()
    with write_tx(conn):
        if outbox_id is not None:
            conn.execute(
                "UPDATE outbox SET status = 'PARKED', last_error = ? WHERE id = ?",
                (detail, outbox_id),
            )
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")

        _update_txn_locked(
            conn,
            row,
            fields={"review_status": "UNRESOLVED_MANUAL_REVIEW"},
            now=now,
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="BANK_CONFLICT_409",
            detail={"side": side, "verb": verb, "detail": detail},
            ts=now,
        )
        updated = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert updated is not None
        return format_payment(updated)


def record_retry_or_park(
    conn: sqlite3.Connection,
    *,
    outbox_id: int,
    attempts: int,
    next_attempt_at: str,
    error: str,
    max_attempts: int = 5,
) -> str:
    """Update outbox attempt count/backoff or mark PARKED after max_attempts."""
    with write_tx(conn):
        if attempts >= max_attempts:
            conn.execute(
                """
                UPDATE outbox
                SET attempts = ?, status = 'PARKED', last_error = ?
                WHERE id = ? AND status = 'PENDING'
                """,
                (attempts, error, outbox_id),
            )
            return "PARKED"
        conn.execute(
            """
            UPDATE outbox
            SET attempts = ?, next_attempt_at = ?, last_error = ?
            WHERE id = ? AND status = 'PENDING'
            """,
            (attempts, next_attempt_at, error, outbox_id),
        )
        return "PENDING"


def sweep_parked_outbox(
    conn: sqlite3.Connection,
    *,
    interval_s: float = 60.0,
    max_age_s: float = 3600.0,
) -> int:
    """Re-enqueue eligible PARKED outbox rows for bounded autonomous recovery.

    Skips any transaction flagged for manual review (only re-drives rows where
    ``review_status`` is NULL or ``'NONE'``) and ignores transactions older than
    ``max_age_s``.
    """
    now = utc_now_iso()
    cutoff_retry = iso_after(-interval_s)
    cutoff_age = iso_after(-max_age_s)
    with write_tx(conn):
        cur = conn.execute(
            """
            UPDATE outbox
            SET status = 'PENDING', attempts = 0, next_attempt_at = ?
            WHERE status = 'PARKED'
              AND next_attempt_at <= ?
              AND txn_id IN (
                SELECT txn_id FROM transactions
                WHERE created_at >= ?
                  AND (review_status IS NULL OR review_status = 'NONE')
              )
            """,
            (now, cutoff_retry, cutoff_age),
        )
        return int(cur.rowcount)


def sweep_expired_deadlines(conn: sqlite3.Connection) -> list[str]:
    """Abort undecided transactions whose deadline has passed."""
    now = utc_now_iso()
    candidates = conn.execute(
        """
        SELECT txn_id FROM transactions
        WHERE decision IS NULL
          AND state IN ('INITIATED', 'PENDING')
          AND deadline_at <= ?
        ORDER BY deadline_at ASC
        """,
        (now,),
    ).fetchall()

    aborted: list[str] = []
    for cand in candidates:
        txn_id = str(cand["txn_id"])
        with write_tx(conn):
            row = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
            ).fetchone()
            if (
                row is None
                or row["decision"] is not None
                or str(row["state"]) not in ("INITIATED", "PENDING")
                or str(row["deadline_at"]) > now
            ):
                continue

            reason = str(row["fail_reason"] or "deadline_expired")
            if int(row["sent_any"]) == 0 and str(row["state"]) == "INITIATED":
                conn.execute(
                    """
                    UPDATE outbox
                    SET status = 'CANCELLED'
                    WHERE txn_id = ? AND verb = 'prepare' AND status = 'PENDING'
                    """,
                    (txn_id,),
                )
                _update_txn_locked(
                    conn,
                    row,
                    new_state="FAILED",
                    fields={"decision": "ABORT", "fail_reason": reason},
                    now=now,
                )
                append_audit(
                    conn,
                    txn_id=txn_id,
                    event="DEADLINE_ABORT_UNSENT",
                    detail={"reason": reason},
                    ts=now,
                )
            else:
                _update_txn_locked(
                    conn,
                    row,
                    fields={"decision": "ABORT", "fail_reason": reason},
                    now=now,
                )
                _enqueue_abort_pair(conn, row, reason=reason, now=now)
                append_audit(
                    conn,
                    txn_id=txn_id,
                    event="DEADLINE_ABORT",
                    detail={"reason": reason},
                    ts=now,
                )
            aborted.append(txn_id)
    return aborted


def redrive_txn(conn: sqlite3.Connection, txn_id: str) -> dict[str, Any]:
    """Re-queue PARKED or missing commit/abort outbox rows for a transaction."""
    now = utc_now_iso()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")

        cur = conn.execute(
            """
            UPDATE outbox
            SET status = 'PENDING', attempts = 0, next_attempt_at = ?, last_error = NULL
            WHERE txn_id = ? AND status = 'PARKED'
            """,
            (now, txn_id),
        )
        requeued = cur.rowcount

        decision = row["decision"]
        if decision == "COMMIT":
            for ack_col, target in (
                ("debit_ack", str(row["debit_node"])),
                ("credit_ack", str(row["credit_node"])),
            ):
                if int(row[ack_col]) == 0:
                    existing = conn.execute(
                        "SELECT id, status FROM outbox WHERE txn_id = ? AND target = ? AND verb = 'commit'",
                        (txn_id, target),
                    ).fetchone()
                    if existing is None:
                        _enqueue_outbox(
                            conn,
                            txn_id=txn_id,
                            target=target,
                            verb="commit",
                            payload={"txn_id": txn_id},
                            next_attempt_at=now,
                        )
                        requeued += 1
                    elif str(existing["status"]) != "PENDING":
                        conn.execute(
                            "UPDATE outbox SET status='PENDING', attempts=0, next_attempt_at=?, last_error=NULL WHERE id=?",
                            (now, int(existing["id"])),
                        )
                        requeued += 1
        elif decision == "ABORT":
            reason = str(row["fail_reason"] or "redrive_abort")
            for ack_col, target in (
                ("debit_ack", str(row["debit_node"])),
                ("credit_ack", str(row["credit_node"])),
            ):
                if int(row[ack_col]) == 0:
                    existing = conn.execute(
                        "SELECT id, status FROM outbox WHERE txn_id = ? AND target = ? AND verb = 'abort'",
                        (txn_id, target),
                    ).fetchone()
                    if existing is None:
                        _enqueue_outbox(
                            conn,
                            txn_id=txn_id,
                            target=target,
                            verb="abort",
                            payload={"txn_id": txn_id, "reason": reason},
                            next_attempt_at=now,
                        )
                        requeued += 1
                    elif str(existing["status"]) != "PENDING":
                        conn.execute(
                            "UPDATE outbox SET status='PENDING', attempts=0, next_attempt_at=?, last_error=NULL WHERE id=?",
                            (now, int(existing["id"])),
                        )
                        requeued += 1

        append_audit(
            conn,
            txn_id=txn_id,
            event="REDRIVE",
            detail={"requeued": requeued},
            ts=now,
        )
        return {"txn_id": txn_id, "requeued": requeued, "payment": format_payment(row)}


def create_reversal(
    conn: sqlite3.Connection,
    *,
    original_txn_id: str,
    client_id: str,
    idem_key: str,
    client_ref: str | None = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> tuple[dict[str, Any], bool]:
    """Create a compensating REVERSAL with swapped roles for a CONFIRMED payment."""
    if not idem_key:
        raise ValueError("Idempotency-Key must be non-empty")

    now = utc_now_iso()
    deadline_at = iso_after(deadline_seconds)

    with write_tx(conn):
        orig = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (original_txn_id,)
        ).fetchone()
        if orig is None:
            raise NotFoundError(f"transaction {original_txn_id} not found")

        # Swap roles: debit original credit side, credit original debit side.
        debit_node = str(orig["credit_node"])
        debit_account = str(orig["credit_account"])
        credit_node = str(orig["debit_node"])
        credit_account = str(orig["debit_account"])
        amount_paise = int(orig["amount_paise"])

        request_hash = compute_request_hash(
            kind="REVERSAL",
            debit_node=debit_node,
            debit_account=debit_account,
            credit_node=credit_node,
            credit_account=credit_account,
            amount_paise=amount_paise,
        )

        existing_key = conn.execute(
            "SELECT request_hash, txn_id FROM idempotency_keys "
            "WHERE client_id = ? AND idem_key = ?",
            (client_id, idem_key),
        ).fetchone()
        if existing_key is not None:
            if str(existing_key["request_hash"]) != request_hash:
                raise IdempotencyConflictError(
                    f"idempotency key '{idem_key}' already used with a different payload"
                )
            existing_txn = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?",
                (str(existing_key["txn_id"]),),
            ).fetchone()
            assert existing_txn is not None
            return format_payment(existing_txn), False

        if str(orig["kind"]) != "PAYMENT":
            raise IllegalTransitionError("cannot reverse a REVERSAL transaction")
        if str(orig["state"]) != "CONFIRMED":
            raise IllegalTransitionError(
                f"only CONFIRMED payments can be reversed (current state={orig['state']})"
            )

        txn_id = str(uuid.uuid4())
        try:
            conn.execute(
                """
                INSERT INTO transactions(
                  txn_id, kind, original_txn_id, client_id, client_ref,
                  debit_node, debit_account, credit_node, credit_account,
                  amount_paise, state, decision, debit_vote, credit_vote,
                  debit_ack, credit_ack, sent_any, review_status, fail_reason,
                  version, deadline_at, created_at, updated_at
                )
                VALUES (?, 'REVERSAL', ?, ?, ?, ?, ?, ?, ?, ?, 'INITIATED', NULL, NULL, NULL,
                        0, 0, 0, 'NONE', NULL, 0, ?, ?, ?)
                """,
                (
                    txn_id,
                    original_txn_id,
                    client_id,
                    client_ref or f"rev-{original_txn_id[:8]}",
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
        except sqlite3.IntegrityError as exc:
            raise IllegalTransitionError(
                f"a live reversal already exists for transaction {original_txn_id}"
            ) from exc

        conn.execute(
            """
            INSERT INTO idempotency_keys(client_id, idem_key, request_hash, txn_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (client_id, idem_key, request_hash, txn_id, now),
        )
        _enqueue_outbox(
            conn,
            txn_id=txn_id,
            target=debit_node,
            verb="prepare",
            payload={
                "txn_id": txn_id,
                "side": "DEBIT",
                "account_id": debit_account,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
            },
            next_attempt_at=now,
        )
        _enqueue_outbox(
            conn,
            txn_id=txn_id,
            target=credit_node,
            verb="prepare",
            payload={
                "txn_id": txn_id,
                "side": "CREDIT",
                "account_id": credit_account,
                "amount_paise": amount_paise,
                "request_hash": request_hash,
            },
            next_attempt_at=now,
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="REVERSAL_ACCEPTED",
            detail={
                "original_txn_id": original_txn_id,
                "client_id": client_id,
                "idem_key": idem_key,
                "debit_node": debit_node,
                "debit_account": debit_account,
                "credit_node": credit_node,
                "credit_account": credit_account,
                "amount_paise": amount_paise,
            },
            ts=now,
        )
        txn_row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert txn_row is not None
        return format_payment(txn_row), True


def flag_review(
    conn: sqlite3.Connection, txn_id: str, *, note: str | None = None
) -> dict[str, Any]:
    """Overlay UNRESOLVED_MANUAL_REVIEW flag without changing lifecycle state or moving money."""
    now = utc_now_iso()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")
        if str(row["review_status"]) != "ACKNOWLEDGED":
            _update_txn_locked(
                conn,
                row,
                fields={"review_status": "UNRESOLVED_MANUAL_REVIEW"},
                now=now,
            )
            append_audit(
                conn,
                txn_id=txn_id,
                event="RECON_ESCALATED",
                detail={"note": note},
                ts=now,
            )
        updated = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert updated is not None
        return format_payment(updated)


def acknowledge_review(
    conn: sqlite3.Connection, txn_id: str, *, note: str | None = None
) -> dict[str, Any]:
    """Mark a flagged transaction ACKNOWLEDGED without moving money."""
    now = utc_now_iso()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")
        _update_txn_locked(
            conn,
            row,
            fields={"review_status": "ACKNOWLEDGED"},
            now=now,
        )
        append_audit(
            conn,
            txn_id=txn_id,
            event="RECON_ACKNOWLEDGED",
            detail={"note": note},
            ts=now,
        )
        updated = conn.execute(
            "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
        ).fetchone()
        assert updated is not None
        return format_payment(updated)


def apply_recon_action(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    action: str,
    side: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Apply a reconciliation repair action through guarded, idempotent paths."""
    if action in ("redrive_commit", "redrive_abort"):
        return redrive_txn(conn, txn_id)

    if action == "record_acks_confirm":
        record_final_ack(conn, txn_id=txn_id, side="DEBIT", verb="commit")
        payment = record_final_ack(conn, txn_id=txn_id, side="CREDIT", verb="commit")
        return {"txn_id": txn_id, "action": action, "payment": payment}

    if action == "record_ack":
        if side not in ("DEBIT", "CREDIT"):
            raise ValueError("side ('DEBIT' or 'CREDIT') is required for record_ack")
        row = get_raw_txn(conn, txn_id)
        if row is None:
            raise NotFoundError(f"transaction {txn_id} not found")
        verb = "commit" if row["decision"] == "COMMIT" else "abort"
        return {
            "txn_id": txn_id,
            "action": action,
            "payment": record_final_ack(conn, txn_id=txn_id, side=side, verb=verb),
        }

    now = utc_now_iso()
    if action == "decide_abort":
        with write_tx(conn):
            row = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"transaction {txn_id} not found")
            if row["decision"] is None:
                reason = note or "recon_deadline_abort"
                if int(row["sent_any"]) == 0 and str(row["state"]) == "INITIATED":
                    conn.execute(
                        "UPDATE outbox SET status='CANCELLED' WHERE txn_id=? AND verb='prepare' AND status='PENDING'",
                        (txn_id,),
                    )
                    _update_txn_locked(
                        conn,
                        row,
                        new_state="FAILED",
                        fields={"decision": "ABORT", "fail_reason": reason},
                        now=now,
                    )
                else:
                    _update_txn_locked(
                        conn,
                        row,
                        fields={"decision": "ABORT", "fail_reason": reason},
                        now=now,
                    )
                    _enqueue_abort_pair(conn, row, reason=reason, now=now)
                append_audit(
                    conn,
                    txn_id=txn_id,
                    event="RECON_DECIDE_ABORT",
                    detail={"reason": reason},
                    ts=now,
                )
            updated = conn.execute(
                "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
            ).fetchone()
            assert updated is not None
            return {"txn_id": txn_id, "action": action, "payment": format_payment(updated)}

    if action == "flag_review":
        return {"txn_id": txn_id, "action": action, "payment": flag_review(conn, txn_id, note=note)}

    if action == "acknowledge_review":
        return {
            "txn_id": txn_id,
            "action": action,
            "payment": acknowledge_review(conn, txn_id, note=note),
        }

    raise ValueError(f"unsupported recon action: {action}")


def get_raw_txn(conn: sqlite3.Connection, txn_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM transactions WHERE txn_id = ?", (txn_id,)
    ).fetchone()


def get_payment(conn: sqlite3.Connection, txn_id: str) -> dict[str, Any]:
    row = get_raw_txn(conn, txn_id)
    if row is None:
        raise NotFoundError(f"transaction {txn_id} not found")
    return format_payment(row)


def list_payments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM transactions ORDER BY created_at DESC, txn_id ASC"
    ).fetchall()
    return [format_payment(row) for row in rows]


def list_transactions_raw(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM transactions ORDER BY created_at ASC, txn_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def list_outbox(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM outbox ORDER BY id ASC").fetchall()
    return [dict(row) for row in rows]


def list_pending_outbox(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict[str, Any]]:
    now = utc_now_iso()
    rows = conn.execute(
        """
        SELECT o.*, t.debit_node, t.credit_node, t.client_ref
        FROM outbox o
        JOIN transactions t ON t.txn_id = o.txn_id
        WHERE o.status = 'PENDING' AND o.next_attempt_at <= ?
        ORDER BY o.id ASC
        LIMIT ?
        """,
        (now, limit),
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


def get_snapshot(conn: sqlite3.Connection, *, node_name: str = "switch") -> dict[str, Any]:
    txns = list_transactions_raw(conn)
    outbox = list_outbox(conn)
    valid, count, head_seq, head_hash, error = verify_chain(conn)
    return {
        "node": node_name,
        "taken_at": utc_now_iso(),
        "transactions": txns,
        "outbox": outbox,
        "audit_chain": {
            "valid": valid,
            "count": count,
            "head_seq": head_seq,
            "head_hash": head_hash,
            "error": error,
        },
        "head_seq": head_seq,
        "head_hash": head_hash,
    }
