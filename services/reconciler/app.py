"""Reconciler service — bank-first snapshots, pure decision table, review queue.

Communicates with switch, issuer, and acquirer ONLY through the chaos proxy
(``http://chaos:8100/to/{target}/{path}``) with ``X-Source: reconciler`` and
never opens another node's SQLite database directly.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from common.db import connect, init_schema, utc_now_iso, write_tx
from services.reconciler.classify import (
    check_bank_snapshot_invariants,
    classify_transaction,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
MAX_PASSES = 5
AUTO_ACTIONS = frozenset(
    {"RECORD_ACKS_CONFIRM", "REDRIVE_COMMIT", "REDRIVE_ABORT", "DECIDE_ABORT"}
)


class AcknowledgeRequest(BaseModel):
    note: str = Field(min_length=1)


def _init_recon_db(conn: sqlite3.Connection) -> None:
    init_schema(conn, SCHEMA_PATH)


def _upsert_discrepancy(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    category: str,
    evidence: dict[str, Any],
    explanation: str,
    action: str | None,
    status: str,
    run_id: str,
) -> dict[str, Any]:
    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM discrepancies WHERE txn_id = ? AND category = ?",
            (txn_id, category),
        ).fetchone()
        evidence_json = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO discrepancies(
                  txn_id, category, evidence, explanation, action, status,
                  first_run, resolved_run, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    txn_id,
                    category,
                    evidence_json,
                    explanation,
                    action,
                    status,
                    run_id,
                    run_id if status == "AUTO_RESOLVED" else None,
                ),
            )
            row_id = int(cur.lastrowid)
        else:
            row_id = int(existing["id"])
            # Preserve ACKNOWLEDGED status once operator has signed off.
            next_status = (
                "ACKNOWLEDGED" if str(existing["status"]) == "ACKNOWLEDGED" else status
            )
            resolved_run = (
                run_id
                if next_status == "AUTO_RESOLVED"
                else existing["resolved_run"]
            )
            conn.execute(
                """
                UPDATE discrepancies
                SET evidence = ?, explanation = ?, action = ?, status = ?, resolved_run = ?
                WHERE id = ?
                """,
                (
                    evidence_json,
                    explanation,
                    action,
                    next_status,
                    resolved_run,
                    row_id,
                ),
            )
        row = conn.execute(
            "SELECT * FROM discrepancies WHERE id = ?", (row_id,)
        ).fetchone()
        assert row is not None
        return _format_discrepancy(row)


def _format_discrepancy(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        data["evidence"] = json.loads(data["evidence"])
    except (TypeError, json.JSONDecodeError):
        pass
    return data


def _check_and_record_anchor(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    node: str,
    seq: int,
    head_hash: str,
) -> tuple[bool, str | None]:
    prev = conn.execute(
        "SELECT seq, hash FROM chain_anchors WHERE node = ? ORDER BY rowid DESC LIMIT 1",
        (node,),
    ).fetchone()
    if prev is not None:
        prev_seq = int(prev["seq"])
        prev_hash = str(prev["hash"])
        if seq < prev_seq:
            return (
                False,
                f"anchor rollback detected on {node}: seq {seq} < anchored {prev_seq}",
            )
        if seq == prev_seq and head_hash != prev_hash:
            return (
                False,
                f"anchor hash mismatch on {node} at seq {seq}: {head_hash} != {prev_hash}",
            )
    with write_tx(conn):
        conn.execute(
            "INSERT INTO chain_anchors(run_id, node, seq, hash) VALUES (?, ?, ?, ?)",
            (run_id, node, seq, head_hash),
        )
    return True, None


def create_app(
    *,
    db_path: str | None = None,
    node_name: str | None = None,
    mode: str | None = None,
    proxy_base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    resolved_node = node_name or os.environ.get("NODE_NAME", "reconciler")
    resolved_mode = mode or os.environ.get("MODE", "resilient")
    resolved_db = db_path or os.environ.get("DB_PATH", "/data/reconciler.db")
    resolved_proxy = (
        proxy_base_url
        or os.environ.get("CHAOS_PROXY_URL")
        or "http://chaos:8100"
    ).rstrip("/")
    started_at = time.monotonic()

    conn_lock = threading.Lock()
    state: dict[str, sqlite3.Connection | None] = {"conn": None}
    client_holder: dict[str, httpx.AsyncClient | None] = {"client": http_client}

    def get_conn() -> sqlite3.Connection:
        with conn_lock:
            conn = state["conn"]
            if conn is None:
                conn = connect(resolved_db)
                _init_recon_db(conn)
                state["conn"] = conn
            return conn

    async def get_client() -> httpx.AsyncClient:
        if client_holder["client"] is None:
            client_holder["client"] = httpx.AsyncClient(timeout=5.0)
        return client_holder["client"]

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        get_conn()
        owns_client = client_holder["client"] is None
        if owns_client:
            client_holder["client"] = httpx.AsyncClient(timeout=5.0)
        try:
            yield
        finally:
            if owns_client and client_holder["client"] is not None:
                await client_holder["client"].aclose()
                client_holder["client"] = None
            with conn_lock:
                conn = state["conn"]
                if conn is not None:
                    conn.close()
                    state["conn"] = None

    app = FastAPI(title="payrecon-reconciler", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    headers = {"X-Source": "reconciler"}

    async def proxy_get(target: str, path: str) -> httpx.Response:
        client = await get_client()
        return await client.get(
            f"{resolved_proxy}/to/{target}/{path.lstrip('/')}",
            headers=headers,
            timeout=5.0,
        )

    async def proxy_post(
        target: str, path: str, payload: dict[str, Any] | None = None
    ) -> httpx.Response:
        client = await get_client()
        return await client.post(
            f"{resolved_proxy}/to/{target}/{path.lstrip('/')}",
            json=payload if payload is not None else {},
            headers=headers,
            timeout=5.0,
        )

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "reconciler",
            "node": resolved_node,
            "mode": resolved_mode,
            "pid": os.getpid(),
            "uptime": round(time.monotonic() - started_at, 3),
        }

    @app.post("/reconcile/run")
    async def reconcile_run(grace_s: float = 5.0) -> dict[str, Any]:
        conn = get_conn()
        run_id = str(uuid.uuid4())
        started_at_iso = utc_now_iso()

        # Step 1: Health-check all 3 nodes via chaos proxy.
        unreachable: list[str] = []
        for node in ("switch", "issuer", "acquirer"):
            try:
                resp = await proxy_get(node, "health")
                if resp.status_code != 200:
                    unreachable.append(node)
            except Exception:  # noqa: BLE001
                unreachable.append(node)

        if unreachable:
            finished_at_iso = utc_now_iso()
            with write_tx(conn):
                conn.execute(
                    """
                    INSERT INTO recon_runs(run_id, started_at, finished_at, partial, scanned, auto_actions, escalated)
                    VALUES (?, ?, ?, 1, 0, 0, 0)
                    """,
                    (run_id, started_at_iso, finished_at_iso),
                )
            return {
                "run_id": run_id,
                "started_at": started_at_iso,
                "finished_at": finished_at_iso,
                "partial": True,
                "unreachable_nodes": unreachable,
                "scanned": 0,
                "auto_actions": 0,
                "escalated": 0,
                "passes": 0,
                "discrepancies": [],
            }

        total_auto = 0
        total_escalated = 0
        last_scanned = 0
        passes_run = 0
        partial = False
        prev_escalations: set[tuple[str, str]] = set()
        open_keys_final: set[tuple[str, str]] = set()
        reported_discrepancies: list[dict[str, Any]] = []

        # Track existing escalations already confirmed in prior runs.
        already_escalated_keys = {
            (str(r["txn_id"]), str(r["category"]))
            for r in conn.execute(
                "SELECT txn_id, category FROM discrepancies "
                "WHERE status IN ('UNRESOLVED_MANUAL_REVIEW', 'ACKNOWLEDGED')"
            ).fetchall()
        }

        for pass_idx in range(MAX_PASSES):
            passes_run = pass_idx + 1
            # Step 2: Fetch bank snapshots FIRST, switch snapshot LAST.
            snapshots: dict[str, dict[str, Any]] = {}
            failed_fetch: list[str] = []
            for node in ("issuer", "acquirer", "switch"):
                try:
                    snap_resp = await proxy_get(node, "snapshot")
                    if snap_resp.status_code != 200:
                        failed_fetch.append(node)
                    else:
                        snapshots[node] = snap_resp.json()
                except Exception:  # noqa: BLE001
                    failed_fetch.append(node)

            if failed_fetch:
                partial = True
                unreachable.extend(failed_fetch)
                break

            # Step 3: Verify hash chains, I1-I3, and chain anchors.
            bad_nodes: set[str] = set()
            for node in ("issuer", "acquirer", "switch"):
                snap = snapshots[node]
                chain = snap.get("audit_chain", {})
                if not chain.get("valid", False):
                    bad_nodes.add(node)
                    _upsert_discrepancy(
                        conn,
                        txn_id=f"node:{node}",
                        category="NODE_INTEGRITY_FAILURE",
                        evidence={"node": node, "audit_chain": chain},
                        explanation=f"Hash chain verification failed on {node}: {chain.get('error')}",
                        action="ESCALATE_REVIEW",
                        status="UNRESOLVED_MANUAL_REVIEW",
                        run_id=run_id,
                    )
                    continue

                if node in ("issuer", "acquirer"):
                    inv_ok, inv_errs = check_bank_snapshot_invariants(snap)
                    if not inv_ok:
                        bad_nodes.add(node)
                        _upsert_discrepancy(
                            conn,
                            txn_id=f"node:{node}",
                            category="NODE_INTEGRITY_FAILURE",
                            evidence={"node": node, "invariant_errors": inv_errs},
                            explanation=f"Bank invariants I1-I3 failed on {node}: {'; '.join(inv_errs)}",
                            action="ESCALATE_REVIEW",
                            status="UNRESOLVED_MANUAL_REVIEW",
                            run_id=run_id,
                        )
                        continue

                anchor_ok, anchor_err = _check_and_record_anchor(
                    conn,
                    run_id=run_id,
                    node=node,
                    seq=int(snap.get("head_seq", 0)),
                    head_hash=str(snap.get("head_hash", "")),
                )
                if not anchor_ok:
                    bad_nodes.add(node)
                    _upsert_discrepancy(
                        conn,
                        txn_id=f"node:{node}",
                        category="NODE_INTEGRITY_FAILURE",
                        evidence={"node": node, "anchor_error": anchor_err},
                        explanation=f"Audit chain anchor continuity failed on {node}: {anchor_err}",
                        action="ESCALATE_REVIEW",
                        status="UNRESOLVED_MANUAL_REVIEW",
                        run_id=run_id,
                    )

            # Step 4: Index all records by txn_id.
            switch_txns = {
                str(t["txn_id"]): t for t in snapshots["switch"].get("transactions", [])
            }
            ops_by_bank: dict[str, dict[str, dict[str, Any]]] = {}
            entries_by_bank: dict[str, dict[str, list[dict[str, Any]]]] = {}
            all_txn_ids: set[str] = set(switch_txns)

            for bank in ("issuer", "acquirer"):
                ops_map = {
                    str(o["txn_id"]): o for o in snapshots[bank].get("ops", [])
                }
                ent_map: dict[str, list[dict[str, Any]]] = {}
                for e in snapshots[bank].get("ledger_entries", []):
                    tid = str(e["txn_id"])
                    ent_map.setdefault(tid, []).append(e)
                ops_by_bank[bank] = ops_map
                entries_by_bank[bank] = ent_map
                all_txn_ids.update(ops_map)
                all_txn_ids.update(ent_map)

            last_scanned = len(all_txn_ids)
            now_iso = utc_now_iso()

            auto_this_pass = 0
            seen_escalations: set[tuple[str, str]] = set()
            unconfirmed_escalations: set[tuple[str, str]] = set()
            current_pass_keys: set[tuple[str, str]] = set()

            # Step 5 & 6: Classify and dispatch repairs or 2-scan escalations.
            for txn_id in sorted(all_txn_ids):
                stxn = switch_txns.get(txn_id)
                if stxn is not None:
                    d_bank = str(stxn["debit_node"])
                    c_bank = str(stxn["credit_node"])
                else:
                    d_bank, c_bank = "issuer", "acquirer"

                d_op = ops_by_bank.get(d_bank, {}).get(txn_id)
                c_op = ops_by_bank.get(c_bank, {}).get(txn_id)
                d_entries = entries_by_bank.get(d_bank, {}).get(txn_id, [])
                c_entries = entries_by_bank.get(c_bank, {}).get(txn_id, [])

                finding = classify_transaction(
                    txn_id=txn_id,
                    switch_txn=stxn,
                    debit_op=d_op,
                    credit_op=c_op,
                    debit_entries=d_entries,
                    credit_entries=c_entries,
                    now_iso=now_iso,
                    grace_s=grace_s,
                )
                if finding is None:
                    continue

                cat = finding["category"]
                action = finding["action"]
                key = (txn_id, cat)
                current_pass_keys.add(key)

                if action in AUTO_ACTIONS:
                    if bad_nodes:
                        # Do not perform automatic repairs when any node failed integrity.
                        continue
                    disc = _upsert_discrepancy(
                        conn,
                        txn_id=txn_id,
                        category=cat,
                        evidence=finding["evidence"],
                        explanation=finding["explanation"],
                        action=action,
                        status="OPEN",
                        run_id=run_id,
                    )
                    reported_discrepancies.append(disc)
                    try:
                        if action == "RECORD_ACKS_CONFIRM":
                            r = await proxy_post(
                                "switch",
                                "internal/apply-recon",
                                {"txn_id": txn_id, "action": "record_acks_confirm"},
                            )
                        elif action in ("REDRIVE_COMMIT", "REDRIVE_ABORT"):
                            r = await proxy_post(
                                "switch", f"internal/redrive/{txn_id}"
                            )
                        else:  # DECIDE_ABORT
                            r = await proxy_post(
                                "switch",
                                "internal/apply-recon",
                                {
                                    "txn_id": txn_id,
                                    "action": "decide_abort",
                                    "note": finding["explanation"],
                                },
                            )
                        if r.status_code == 200:
                            auto_this_pass += 1
                            total_auto += 1
                    except Exception:  # noqa: BLE001
                        partial = True
                else:
                    # 2-consecutive-scan escalation filter
                    seen_escalations.add(key)
                    if key in prev_escalations or key in already_escalated_keys:
                        disc = _upsert_discrepancy(
                            conn,
                            txn_id=txn_id,
                            category=cat,
                            evidence=finding["evidence"],
                            explanation=finding["explanation"],
                            action=action,
                            status="UNRESOLVED_MANUAL_REVIEW",
                            run_id=run_id,
                        )
                        reported_discrepancies.append(disc)
                        if key not in already_escalated_keys:
                            total_escalated += 1
                            already_escalated_keys.add(key)
                        if (
                            stxn is not None
                            and disc["status"] == "UNRESOLVED_MANUAL_REVIEW"
                        ):
                            try:
                                await proxy_post(
                                    "switch",
                                    f"internal/flag-review/{txn_id}",
                                    {"note": finding["explanation"]},
                                )
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        unconfirmed_escalations.add(key)

            open_keys_final = current_pass_keys
            prev_escalations = seen_escalations

            if auto_this_pass > 0 and pass_idx < MAX_PASSES - 1:
                await asyncio.sleep(0.35)
                continue
            if unconfirmed_escalations and pass_idx < MAX_PASSES - 1:
                await asyncio.sleep(0.25)
                continue
            break

        # Mark previously OPEN discrepancies that resolved cleanly as AUTO_RESOLVED.
        if not partial:
            with write_tx(conn):
                open_rows = conn.execute(
                    "SELECT id, txn_id, category FROM discrepancies WHERE status = 'OPEN'"
                ).fetchall()
                for row in open_rows:
                    if (str(row["txn_id"]), str(row["category"])) not in open_keys_final:
                        conn.execute(
                            "UPDATE discrepancies SET status = 'AUTO_RESOLVED', resolved_run = ? WHERE id = ?",
                            (run_id, int(row["id"])),
                        )

        finished_at_iso = utc_now_iso()
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO recon_runs(run_id, started_at, finished_at, partial, scanned, auto_actions, escalated)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    started_at_iso,
                    finished_at_iso,
                    1 if partial else 0,
                    last_scanned,
                    total_auto,
                    total_escalated,
                ),
            )

        current_discs = [
            _format_discrepancy(r)
            for r in conn.execute(
                "SELECT * FROM discrepancies ORDER BY id ASC"
            ).fetchall()
        ]
        return {
            "run_id": run_id,
            "started_at": started_at_iso,
            "finished_at": finished_at_iso,
            "partial": partial,
            "unreachable_nodes": unreachable,
            "scanned": last_scanned,
            "auto_actions": total_auto,
            "escalated": total_escalated,
            "passes": passes_run,
            "discrepancies": current_discs,
        }

    @app.get("/reconcile/invariants")
    async def get_invariants() -> dict[str, Any]:
        """Compute live I1-I5 + hash-chain status from bank-first snapshots via chaos proxy."""
        snapshots: dict[str, dict[str, Any]] = {}
        unreachable: list[str] = []
        for node in ("issuer", "acquirer", "switch"):
            try:
                resp = await proxy_get(node, "snapshot")
                if resp.status_code != 200:
                    unreachable.append(node)
                else:
                    snapshots[node] = resp.json()
            except Exception:  # noqa: BLE001
                unreachable.append(node)

        if unreachable:
            return {
                "ok": False,
                "partial": True,
                "unreachable_nodes": unreachable,
                "invariants": None,
            }

        iss = snapshots["issuer"]
        acq = snapshots["acquirer"]
        sw = snapshots["switch"]

        # I1
        iss_sum = sum(int(e["amount_paise"]) for e in iss.get("ledger_entries", []))
        acq_sum = sum(int(e["amount_paise"]) for e in acq.get("ledger_entries", []))
        i1_ok = iss_sum == 0 and acq_sum == 0

        # I2 & I3 (reuse pure snapshot checker)
        iss_ok, iss_errs = check_bank_snapshot_invariants(iss)
        acq_ok, acq_errs = check_bank_snapshot_invariants(acq)
        i2_violations = [e for e in (iss_errs + acq_errs) if e.startswith("I2")]
        i3_violations = [e for e in (iss_errs + acq_errs) if e.startswith("I3")]
        i2_ok = len(i2_violations) == 0
        i3_ok = len(i3_violations) == 0

        # I4: clearing sum and exact half-committed delta
        iss_clr = next(
            (int(a["balance_paise"]) for a in iss.get("accounts", []) if a["account_id"] == "CLEARING"),
            0,
        )
        acq_clr = next(
            (int(a["balance_paise"]) for a in acq.get("accounts", []) if a["account_id"] == "CLEARING"),
            0,
        )
        imbalance = iss_clr + acq_clr
        iss_committed = {
            str(o["txn_id"]): (str(o["side"]), int(o["amount_paise"]))
            for o in iss.get("ops", [])
            if o.get("status") == "COMMITTED"
        }
        acq_committed = {
            str(o["txn_id"]): (str(o["side"]), int(o["amount_paise"]))
            for o in acq.get("ops", [])
            if o.get("status") == "COMMITTED"
        }
        half_committed: list[dict[str, Any]] = []
        expected_delta = 0
        for tid in sorted(set(iss_committed) ^ set(acq_committed)):
            if tid in iss_committed:
                side, amt = iss_committed[tid]
                expected_delta += amt if side == "DEBIT" else -amt
                half_committed.append(
                    {"txn_id": tid, "committed_on": "issuer", "side": side, "amount_paise": amt}
                )
            else:
                side, amt = acq_committed[tid]
                expected_delta += amt if side == "DEBIT" else -amt
                half_committed.append(
                    {"txn_id": tid, "committed_on": "acquirer", "side": side, "amount_paise": amt}
                )
        i4_ok = imbalance == 0

        # I5: CONFIRMED/REVERSED have 2 balanced rows on each bank; FAILED has 0
        iss_entries_by_txn: dict[str, list[dict[str, Any]]] = {}
        for e in iss.get("ledger_entries", []):
            iss_entries_by_txn.setdefault(str(e["txn_id"]), []).append(e)
        acq_entries_by_txn: dict[str, list[dict[str, Any]]] = {}
        for e in acq.get("ledger_entries", []):
            acq_entries_by_txn.setdefault(str(e["txn_id"]), []).append(e)

        i5_violations: list[dict[str, Any]] = []
        confirmed_checked = 0
        failed_checked = 0
        for t in sw.get("transactions", []):
            tid = str(t["txn_id"])
            st = str(t["state"])
            i_rows = iss_entries_by_txn.get(tid, [])
            a_rows = acq_entries_by_txn.get(tid, [])
            i_tot = sum(int(e["amount_paise"]) for e in i_rows)
            a_tot = sum(int(e["amount_paise"]) for e in a_rows)
            if st in ("CONFIRMED", "REVERSED"):
                confirmed_checked += 1
                if len(i_rows) != 2 or len(a_rows) != 2 or i_tot != 0 or a_tot != 0:
                    i5_violations.append(
                        {
                            "txn_id": tid,
                            "state": st,
                            "issuer_entries": len(i_rows),
                            "acquirer_entries": len(a_rows),
                        }
                    )
            elif st == "FAILED":
                failed_checked += 1
                if i_rows or a_rows:
                    i5_violations.append(
                        {
                            "txn_id": tid,
                            "state": st,
                            "issuer_entries": len(i_rows),
                            "acquirer_entries": len(a_rows),
                        }
                    )
        i5_ok = len(i5_violations) == 0

        chains = {
            "switch": sw.get("audit_chain", {"valid": False}),
            "issuer": iss.get("audit_chain", {"valid": False}),
            "acquirer": acq.get("audit_chain", {"valid": False}),
        }
        chains_ok = all(bool(c.get("valid")) for c in chains.values())
        overall_ok = i1_ok and i2_ok and i3_ok and i4_ok and i5_ok and chains_ok

        return {
            "ok": overall_ok,
            "partial": False,
            "unreachable_nodes": [],
            "taken_at": utc_now_iso(),
            "invariants": {
                "I1": {"ok": i1_ok, "issuer_sum": iss_sum, "acquirer_sum": acq_sum},
                "I2": {"ok": i2_ok, "violations": i2_violations},
                "I3": {"ok": i3_ok, "violations": i3_violations},
                "I4": {
                    "ok": i4_ok,
                    "issuer_clearing": iss_clr,
                    "acquirer_clearing": acq_clr,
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
                "audit_chains": chains,
            },
        }

    @app.get("/reconcile/runs")
    def get_runs() -> list[dict[str, Any]]:
        rows = get_conn().execute(
            "SELECT * FROM recon_runs ORDER BY started_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/reconcile/discrepancies")
    def get_discrepancies() -> list[dict[str, Any]]:
        rows = get_conn().execute(
            "SELECT * FROM discrepancies ORDER BY id ASC"
        ).fetchall()
        return [_format_discrepancy(r) for r in rows]

    @app.post("/reconcile/discrepancies/{disc_id}/acknowledge")
    async def acknowledge_discrepancy(
        disc_id: int, req: AcknowledgeRequest
    ) -> dict[str, Any]:
        conn = get_conn()
        with write_tx(conn):
            row = conn.execute(
                "SELECT * FROM discrepancies WHERE id = ?", (disc_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"discrepancy {disc_id} not found"
                )
            conn.execute(
                "UPDATE discrepancies SET status = 'ACKNOWLEDGED', note = ? WHERE id = ?",
                (req.note, disc_id),
            )
            updated = conn.execute(
                "SELECT * FROM discrepancies WHERE id = ?", (disc_id,)
            ).fetchone()
            assert updated is not None
            result = _format_discrepancy(updated)

        txn_id = str(result["txn_id"])
        if not txn_id.startswith("node:"):
            try:
                await proxy_post(
                    "switch",
                    "internal/apply-recon",
                    {
                        "txn_id": txn_id,
                        "action": "acknowledge_review",
                        "note": req.note,
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        return result

    @app.get("/reconcile/anchors")
    def get_anchors() -> list[dict[str, Any]]:
        rows = get_conn().execute(
            "SELECT * FROM chain_anchors ORDER BY rowid DESC LIMIT 100"
        ).fetchall()
        return [dict(r) for r in rows]

    @app.post(
        "/_admin/reset",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: clear recon.db tables for clean test/benchmark runs",
    )
    def admin_reset() -> dict[str, Any]:
        conn = get_conn()
        with write_tx(conn):
            conn.execute("DELETE FROM discrepancies")
            conn.execute("DELETE FROM recon_runs")
            conn.execute("DELETE FROM chain_anchors")
        return {"simulation_only": True, "reset": True}

    return app


app = create_app()
