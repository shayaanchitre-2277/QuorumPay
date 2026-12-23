"""Independent read-only verifier for invariants I1-I5 and SHA-256 audit chains.

Opens switch.db, issuer.db, and acquirer.db directly in read-only mode with
``PRAGMA query_only=ON`` and ``busy_timeout=10000`` without calling service APIs
or writing a single byte.

Requires read access to -wal and -shm files; on WSL2 keep .local_data/ on the
native ext4 filesystem.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.audit import verify_chain  # noqa: E402


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Open a live SQLite WAL database strictly read-only without modifying it."""
    path_str = str(Path(db_path).resolve())
    uri = f"file:{quote(path_str)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _check_bank_i1_i2_i3(conn: sqlite3.Connection, bank_name: str) -> dict[str, Any]:
    ledger_sum = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) FROM ledger_entries"
        ).fetchone()[0]
    )

    accounts = conn.execute("SELECT * FROM accounts ORDER BY account_id ASC").fetchall()
    i2_violations: list[dict[str, Any]] = []
    i3_violations: list[dict[str, Any]] = []

    for acct in accounts:
        acct_id = str(acct["account_id"])
        acct_type = str(acct["type"])
        opening = int(acct["opening_paise"])
        balance = int(acct["balance_paise"])
        held = int(acct["held_paise"])

        delta_sum = int(
            conn.execute(
                "SELECT COALESCE(SUM(amount_paise), 0) FROM ledger_entries WHERE account_id = ?",
                (acct_id,),
            ).fetchone()[0]
        )
        expected_balance = opening + delta_sum
        if balance != expected_balance:
            i2_violations.append(
                {
                    "bank": bank_name,
                    "account_id": acct_id,
                    "balance_paise": balance,
                    "expected_paise": expected_balance,
                }
            )

        if acct_type == "CLEARING":
            if held != 0:
                i3_violations.append(
                    {
                        "bank": bank_name,
                        "account_id": acct_id,
                        "kind": "clearing_nonzero_hold",
                        "held_paise": held,
                    }
                )
        else:
            prepared_debits = int(
                conn.execute(
                    """
                    SELECT COALESCE(SUM(amount_paise), 0)
                    FROM ops
                    WHERE account_id = ? AND side = 'DEBIT' AND status = 'PREPARED'
                    """,
                    (acct_id,),
                ).fetchone()[0]
            )
            if held != prepared_debits:
                i3_violations.append(
                    {
                        "bank": bank_name,
                        "account_id": acct_id,
                        "kind": "held_mismatch",
                        "held_paise": held,
                        "prepared_debits_paise": prepared_debits,
                    }
                )
            if (balance - held) < 0:
                i3_violations.append(
                    {
                        "bank": bank_name,
                        "account_id": acct_id,
                        "kind": "negative_available",
                        "balance_paise": balance,
                        "held_paise": held,
                    }
                )

    clearing_row = conn.execute(
        "SELECT balance_paise FROM accounts WHERE account_id = 'CLEARING'"
    ).fetchone()
    clearing_balance = int(clearing_row["balance_paise"]) if clearing_row else 0

    committed_ops = {
        str(r["txn_id"]): (str(r["side"]), int(r["amount_paise"]))
        for r in conn.execute(
            "SELECT txn_id, side, amount_paise FROM ops WHERE status = 'COMMITTED'"
        ).fetchall()
    }

    valid, count, head_seq, head_hash, error = verify_chain(conn)
    return {
        "ledger_sum": ledger_sum,
        "i2_violations": i2_violations,
        "i3_violations": i3_violations,
        "clearing_balance": clearing_balance,
        "committed_ops": committed_ops,
        "audit_chain": {
            "valid": valid,
            "count": count,
            "head_seq": head_seq,
            "head_hash": head_hash,
            "error": error,
        },
    }


def verify_all(
    *,
    switch_db: str | Path,
    issuer_db: str | Path,
    acquirer_db: str | Path,
    allow_in_flight: bool = False,
) -> dict[str, Any]:
    """Verify I1-I5 and audit hash chains directly from the three SQLite DB files."""
    s_conn = open_readonly(switch_db)
    i_conn = open_readonly(issuer_db)
    a_conn = open_readonly(acquirer_db)
    try:
        iss = _check_bank_i1_i2_i3(i_conn, "issuer")
        acq = _check_bank_i1_i2_i3(a_conn, "acquirer")

        s_valid, s_count, s_seq, s_hash, s_err = verify_chain(s_conn)
        switch_chain = {
            "valid": s_valid,
            "count": s_count,
            "head_seq": s_seq,
            "head_hash": s_hash,
            "error": s_err,
        }

        # I1
        i1_ok = iss["ledger_sum"] == 0 and acq["ledger_sum"] == 0

        # I2
        i2_violations = iss["i2_violations"] + acq["i2_violations"]
        i2_ok = len(i2_violations) == 0

        # I3
        i3_violations = iss["i3_violations"] + acq["i3_violations"]
        i3_ok = len(i3_violations) == 0

        # I4: clearing sum and exact half-committed delta
        iss_clearing = iss["clearing_balance"]
        acq_clearing = acq["clearing_balance"]
        imbalance = iss_clearing + acq_clearing

        iss_committed = iss["committed_ops"]
        acq_committed = acq["committed_ops"]
        half_committed: list[dict[str, Any]] = []
        expected_delta = 0
        for txn_id in sorted(set(iss_committed) ^ set(acq_committed)):
            if txn_id in iss_committed:
                side, amt = iss_committed[txn_id]
                contribution = amt if side == "DEBIT" else -amt
                half_committed.append(
                    {"txn_id": txn_id, "committed_on": "issuer", "side": side, "amount_paise": amt}
                )
            else:
                side, amt = acq_committed[txn_id]
                contribution = amt if side == "DEBIT" else -amt
                half_committed.append(
                    {"txn_id": txn_id, "committed_on": "acquirer", "side": side, "amount_paise": amt}
                )
            expected_delta += contribution

        i4_ok = (imbalance == expected_delta) if allow_in_flight else (imbalance == 0)

        # I5: CONFIRMED/REVERSED have 1 pair (2 rows) on each bank; FAILED has 0
        txns = s_conn.execute(
            "SELECT txn_id, state FROM transactions ORDER BY created_at ASC"
        ).fetchall()
        i5_violations: list[dict[str, Any]] = []
        confirmed_checked = 0
        failed_checked = 0

        def _entry_stats(conn: sqlite3.Connection, txn_id: str) -> tuple[int, int]:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_paise), 0) AS total "
                "FROM ledger_entries WHERE txn_id = ?",
                (txn_id,),
            ).fetchone()
            return int(row["cnt"]), int(row["total"])

        for txn in txns:
            txn_id = str(txn["txn_id"])
            state = str(txn["state"])
            iss_cnt, iss_sum = _entry_stats(i_conn, txn_id)
            acq_cnt, acq_sum = _entry_stats(a_conn, txn_id)

            if state in ("CONFIRMED", "REVERSED"):
                confirmed_checked += 1
                if iss_cnt != 2 or acq_cnt != 2 or iss_sum != 0 or acq_sum != 0:
                    i5_violations.append(
                        {
                            "txn_id": txn_id,
                            "state": state,
                            "issuer_entries": iss_cnt,
                            "issuer_sum": iss_sum,
                            "acquirer_entries": acq_cnt,
                            "acquirer_sum": acq_sum,
                        }
                    )
            elif state == "FAILED":
                failed_checked += 1
                if iss_cnt != 0 or acq_cnt != 0:
                    i5_violations.append(
                        {
                            "txn_id": txn_id,
                            "state": state,
                            "issuer_entries": iss_cnt,
                            "acquirer_entries": acq_cnt,
                        }
                    )

        i5_ok = len(i5_violations) == 0
        chains_ok = (
            switch_chain["valid"]
            and iss["audit_chain"]["valid"]
            and acq["audit_chain"]["valid"]
        )

        overall_ok = i1_ok and i2_ok and i3_ok and i4_ok and i5_ok and chains_ok
        return {
            "ok": overall_ok,
            "invariants": {
                "I1": {
                    "ok": i1_ok,
                    "issuer_sum": iss["ledger_sum"],
                    "acquirer_sum": acq["ledger_sum"],
                },
                "I2": {"ok": i2_ok, "violations": i2_violations},
                "I3": {"ok": i3_ok, "violations": i3_violations},
                "I4": {
                    "ok": i4_ok,
                    "issuer_clearing": iss_clearing,
                    "acquirer_clearing": acq_clearing,
                    "imbalance": imbalance,
                    "expected_in_flight_delta": expected_delta,
                    "half_committed_txns": half_committed,
                },
                "I5": {
                    "ok": i5_ok,
                    "confirmed_checked": confirmed_checked,
                    "failed_checked": failed_checked,
                    "violations": i5_violations,
                },
                "audit_chains": {
                    "switch": switch_chain,
                    "issuer": iss["audit_chain"],
                    "acquirer": acq["audit_chain"],
                },
            },
        }
    finally:
        s_conn.close()
        i_conn.close()
        a_conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Independently verify invariants I1-I5 and SHA-256 audit chains."
    )
    parser.add_argument("--switch-db", default="/data/switch/switch.db")
    parser.add_argument("--issuer-db", default="/data/issuer/issuer.db")
    parser.add_argument("--acquirer-db", default="/data/acquirer/acquirer.db")
    parser.add_argument(
        "--allow-in-flight",
        action="store_true",
        help="Allow I4 clearing difference when equal to exact half-committed delta.",
    )
    args = parser.parse_args(argv)

    report = verify_all(
        switch_db=args.switch_db,
        issuer_db=args.issuer_db,
        acquirer_db=args.acquirer_db,
        allow_in_flight=args.allow_in_flight,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
