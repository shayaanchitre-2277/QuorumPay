"""Pure reconciliation decision-table classifier (zero DB or HTTP side effects)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

CLEARING_ACCOUNT_ID = "CLEARING"
TOMBSTONE_ACCOUNT_ID = "__TOMBSTONE__"


def _parse_iso(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(normalized)


def _is_tombstone(op: dict[str, Any] | None) -> bool:
    if op is None:
        return False
    return (
        op.get("status") == "ABORTED"
        and op.get("account_id") == TOMBSTONE_ACCOUNT_ID
        and op.get("request_hash", "") == ""
    )


def _check_ledger_vs_op(
    op: dict[str, Any] | None, entries: list[dict[str, Any]]
) -> tuple[bool, str | None]:
    if op is None:
        if entries:
            return False, f"found {len(entries)} ledger entries with no op record"
        return True, None

    status = str(op.get("status"))
    if status == "COMMITTED":
        if len(entries) != 2:
            return (
                False,
                f"op is COMMITTED but found {len(entries)} ledger entries (expected 2)",
            )
        total = sum(int(e["amount_paise"]) for e in entries)
        if total != 0:
            return False, f"COMMITTED ledger pair sums to {total} (expected 0)"
        by_acct = {str(e["account_id"]): int(e["amount_paise"]) for e in entries}
        acct_id = str(op["account_id"])
        amt = int(op["amount_paise"])
        if acct_id not in by_acct or CLEARING_ACCOUNT_ID not in by_acct:
            return (
                False,
                f"COMMITTED ledger pair missing {acct_id} or {CLEARING_ACCOUNT_ID}",
            )
        expected_delta = -amt if op["side"] == "DEBIT" else amt
        if by_acct[acct_id] != expected_delta:
            return (
                False,
                f"COMMITTED ledger entry {by_acct[acct_id]} != expected {expected_delta}",
            )
        return True, None

    if entries:
        return (
            False,
            f"op is {status} but found {len(entries)} ledger entries (expected 0)",
        )
    return True, None


def _check_op_matches_switch(
    switch_txn: dict[str, Any],
    op: dict[str, Any] | None,
    *,
    expected_side: str,
    expected_account: str,
) -> str | None:
    if op is None or _is_tombstone(op):
        return None
    if str(op.get("side")) != expected_side:
        return f"side mismatch: bank={op.get('side')} switch={expected_side}"
    if str(op.get("account_id")) != expected_account:
        return (
            f"account mismatch: bank={op.get('account_id')} switch={expected_account}"
        )
    if int(op.get("amount_paise")) != int(switch_txn["amount_paise"]):
        return (
            f"amount mismatch: bank={op.get('amount_paise')} "
            f"switch={switch_txn['amount_paise']}"
        )
    return None


def classify_transaction(
    *,
    txn_id: str,
    switch_txn: dict[str, Any] | None,
    debit_op: dict[str, Any] | None,
    credit_op: dict[str, Any] | None,
    debit_entries: list[dict[str, Any]] | None = None,
    credit_entries: list[dict[str, Any]] | None = None,
    now_iso: str,
    grace_s: float = 5.0,
) -> dict[str, Any] | None:
    """Classify one transaction from bank and switch snapshot evidence.

    Returns ``{"txn_id", "category", "action", "explanation", "evidence"}`` or
    ``None`` when the transaction is consistent / still cleanly in flight.
    """
    d_entries = list(debit_entries or [])
    c_entries = list(credit_entries or [])

    evidence: dict[str, Any] = {
        "switch_state": switch_txn["state"] if switch_txn else None,
        "switch_decision": switch_txn["decision"] if switch_txn else None,
        "debit_ack": switch_txn["debit_ack"] if switch_txn else None,
        "credit_ack": switch_txn["credit_ack"] if switch_txn else None,
        "debit_op_status": debit_op["status"] if debit_op else None,
        "credit_op_status": credit_op["status"] if credit_op else None,
        "debit_entries_count": len(d_entries),
        "credit_entries_count": len(c_entries),
    }

    def result(category: str, action: str, explanation: str) -> dict[str, Any]:
        return {
            "txn_id": txn_id,
            "category": category,
            "action": action,
            "explanation": explanation,
            "evidence": evidence,
        }

    # Row 8: No switch record + any bank record -> orphan review
    if switch_txn is None:
        if debit_op or credit_op or d_entries or c_entries:
            return result(
                "ORPHAN_BANK_RECORD",
                "ESCALATE_REVIEW",
                "Bank op or ledger entries exist with no matching switch transaction record.",
            )
        return None

    # Ledger vs op consistency on either bank
    d_ok, d_err = _check_ledger_vs_op(debit_op, d_entries)
    if not d_ok:
        evidence["mismatch_detail"] = f"debit bank: {d_err}"
        return result(
            "LEDGER_OP_MISMATCH",
            "ESCALATE_REVIEW",
            f"Debit bank ledger disagrees with op status ({d_err}).",
        )
    c_ok, c_err = _check_ledger_vs_op(credit_op, c_entries)
    if not c_ok:
        evidence["mismatch_detail"] = f"credit bank: {c_err}"
        return result(
            "LEDGER_OP_MISMATCH",
            "ESCALATE_REVIEW",
            f"Credit bank ledger disagrees with op status ({c_err}).",
        )

    # Amount / account / side mismatch between switch and bank ops
    d_mismatch = _check_op_matches_switch(
        switch_txn,
        debit_op,
        expected_side="DEBIT",
        expected_account=str(switch_txn["debit_account"]),
    )
    if d_mismatch:
        evidence["mismatch_detail"] = f"debit bank: {d_mismatch}"
        return result(
            "DATA_MISMATCH",
            "ESCALATE_REVIEW",
            f"Debit bank op disagrees with switch record ({d_mismatch}).",
        )
    c_mismatch = _check_op_matches_switch(
        switch_txn,
        credit_op,
        expected_side="CREDIT",
        expected_account=str(switch_txn["credit_account"]),
    )
    if c_mismatch:
        evidence["mismatch_detail"] = f"credit bank: {c_mismatch}"
        return result(
            "DATA_MISMATCH",
            "ESCALATE_REVIEW",
            f"Credit bank op disagrees with switch record ({c_mismatch}).",
        )

    state = str(switch_txn["state"])
    decision = switch_txn["decision"]
    d_status = str(debit_op["status"]) if debit_op else None
    c_status = str(credit_op["status"]) if credit_op else None
    d_ack = int(switch_txn.get("debit_ack", 0))
    c_ack = int(switch_txn.get("credit_ack", 0))

    # Row 7: Decision None + either COMMITTED -> ESCALATE_REVIEW
    if decision is None and (d_status == "COMMITTED" or c_status == "COMMITTED"):
        return result(
            "COMMITTED_WITHOUT_DECISION",
            "ESCALATE_REVIEW",
            "A bank committed without a durable COMMIT decision on the switch.",
        )

    # Row 5: Decision ABORT + either COMMITTED -> ESCALATE_REVIEW
    if decision == "ABORT" and (d_status == "COMMITTED" or c_status == "COMMITTED"):
        return result(
            "COMMITTED_ON_ABORT",
            "ESCALATE_REVIEW",
            "Switch decided ABORT, yet at least one bank committed funds.",
        )

    # Row 3: Decision COMMIT + either ABORTED, REJECTED, or missing -> ESCALATE_REVIEW
    if decision == "COMMIT" and (
        d_status in ("ABORTED", "REJECTED", None)
        or c_status in ("ABORTED", "REJECTED", None)
    ):
        return result(
            "SPLIT_OUTCOME",
            "ESCALATE_REVIEW",
            "Switch decided COMMIT, but a bank op is ABORTED, REJECTED, or missing. "
            "No automatic money movement will be attempted.",
        )

    # Already clean & terminal
    if (
        state in ("CONFIRMED", "REVERSED")
        and decision == "COMMIT"
        and d_status == "COMMITTED"
        and c_status == "COMMITTED"
        and d_ack == 1
        and c_ack == 1
    ):
        return None
    if (
        state == "FAILED"
        and decision == "ABORT"
        and d_status != "COMMITTED"
        and c_status != "COMMITTED"
        and d_status != "PREPARED"
        and c_status != "PREPARED"
    ):
        return None

    # Grace period check for non-terminal transactions
    now_dt = _parse_iso(now_iso)
    ref_ts = str(switch_txn.get("updated_at") or switch_txn.get("created_at") or now_iso)
    age_s = (now_dt - _parse_iso(ref_ts)).total_seconds()
    past_deadline = _parse_iso(str(switch_txn["deadline_at"])) <= now_dt

    if age_s < grace_s and not (decision is None and past_deadline):
        return None

    # Row 1: COMMIT + both COMMITTED -> RECORD_ACKS_CONFIRM
    if decision == "COMMIT" and d_status == "COMMITTED" and c_status == "COMMITTED":
        if state not in ("CONFIRMED", "REVERSED") or d_ack == 0 or c_ack == 0:
            return result(
                "MISSING_CONFIRM_ACK",
                "RECORD_ACKS_CONFIRM",
                "Both banks committed; recording missing switch acknowledgements to confirm.",
            )
        return None

    # Row 2: COMMIT + either still PREPARED -> REDRIVE_COMMIT
    if decision == "COMMIT" and (d_status == "PREPARED" or c_status == "PREPARED"):
        return result(
            "STUCK_COMMIT",
            "REDRIVE_COMMIT",
            "Switch decided COMMIT, and at least one bank is still PREPARED; redriving commit.",
        )

    # Row 4: ABORT + neither COMMITTED -> REDRIVE_ABORT
    if decision == "ABORT" and d_status != "COMMITTED" and c_status != "COMMITTED":
        return result(
            "STUCK_ABORT",
            "REDRIVE_ABORT",
            "Switch decided ABORT and neither bank committed; redriving abort to converge.",
        )

    # Row 6: decision=None + past deadline + neither COMMITTED -> DECIDE_ABORT
    if (
        decision is None
        and past_deadline
        and d_status != "COMMITTED"
        and c_status != "COMMITTED"
    ):
        return result(
            "EXPIRED_UNDECIDED",
            "DECIDE_ABORT",
            "Transaction passed its deadline with no decision and no commits; deciding ABORT.",
        )

    return None


def check_bank_snapshot_invariants(snapshot: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify I1-I3 purely from a bank snapshot payload."""
    errors: list[str] = []
    entries = snapshot.get("ledger_entries", [])
    accounts = snapshot.get("accounts", [])
    ops = snapshot.get("ops", [])

    # I1
    total = sum(int(e["amount_paise"]) for e in entries)
    if total != 0:
        errors.append(f"I1 violated: ledger sum is {total}")

    # Index entries and prepared debits by account
    entry_sum_by_acct: dict[str, int] = {}
    for e in entries:
        aid = str(e["account_id"])
        entry_sum_by_acct[aid] = entry_sum_by_acct.get(aid, 0) + int(e["amount_paise"])

    prepared_debits_by_acct: dict[str, int] = {}
    for op in ops:
        if op.get("side") == "DEBIT" and op.get("status") == "PREPARED":
            aid = str(op["account_id"])
            prepared_debits_by_acct[aid] = prepared_debits_by_acct.get(aid, 0) + int(
                op["amount_paise"]
            )

    # I2 and I3
    for acct in accounts:
        aid = str(acct["account_id"])
        opening = int(acct["opening_paise"])
        bal = int(acct["balance_paise"])
        held = int(acct["held_paise"])
        expected_bal = opening + entry_sum_by_acct.get(aid, 0)
        if bal != expected_bal:
            errors.append(f"I2 violated on {aid}: {bal} != {expected_bal}")
        if acct.get("type") == "CLEARING":
            if held != 0:
                errors.append(f"I3 clearing account {aid} has non-zero hold: {held}")
        else:
            expected_held = prepared_debits_by_acct.get(aid, 0)
            if held != expected_held:
                errors.append(f"I3 held mismatch on {aid}: {held} != {expected_held}")
            if (bal - held) < 0:
                errors.append(f"I3 negative available on {aid}: {bal - held}")

    return len(errors) == 0, errors
