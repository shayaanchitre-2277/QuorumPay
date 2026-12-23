"""Bank service (issuer / acquirer) — Phase 1 resilient ledger node."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from common.db import connect
from common.models import (
    AbortRequest,
    AbortResponse,
    AccountRecord,
    AuditResponse,
    BankSnapshot,
    CommitRequest,
    CommitResponse,
    HealthResponse,
    LedgerEntryRecord,
    OpRecord,
    PrepareRequest,
    PrepareResponse,
    SeedRequest,
    SeedResponse,
)
from services.bank import ledger
from services.bank import naive as bank_naive


class BankCrashPointRequest(BaseModel):
    point: Literal["after_commit_before_reply", "none"]


class NaiveApplyRequest(BaseModel):
    txn_id: str
    side: Literal["DEBIT", "CREDIT"]
    account_id: str
    amount_paise: int


def create_app(
    *,
    db_path: str | None = None,
    node_name: str | None = None,
    node_role: str | None = None,
    mode: str | None = None,
) -> FastAPI:
    """Create a FastAPI bank node app bound to a single SQLite database."""
    resolved_node = node_name or os.environ.get("NODE_NAME", "bank")
    resolved_role = (node_role or os.environ.get("NODE_ROLE", "BANK")).upper()
    resolved_mode = mode or os.environ.get("MODE", "resilient")
    resolved_db = db_path or os.environ.get("DB_PATH", f"/data/{resolved_node}.db")
    started_at = time.monotonic()

    conn_lock = threading.Lock()
    state: dict[str, Any] = {"conn": None, "mode": resolved_mode}
    crash_lock = threading.Lock()
    crash_state: dict[str, str] = {"point": "none"}

    def consume_crashpoint(expected: str) -> bool:
        with crash_lock:
            if crash_state["point"] == expected:
                crash_state["point"] = "none"
                return True
            return False

    def _init_for_mode(conn: sqlite3.Connection, target_mode: str) -> None:
        if target_mode == "naive":
            bank_naive.init_bank_naive_db(conn)
        else:
            ledger.init_bank_db(conn)

    def get_conn() -> sqlite3.Connection:
        with conn_lock:
            conn = state["conn"]
            if conn is None:
                conn = connect(resolved_db)
                _init_for_mode(conn, str(state["mode"]))
                state["conn"] = conn
            return conn

    def reset_db(target_mode: str) -> None:
        with conn_lock:
            conn = state["conn"]
            if conn is not None:
                conn.close()
                state["conn"] = None
            for suffix in ("", "-wal", "-shm"):
                p = f"{resolved_db}{suffix}"
                if os.path.exists(p):
                    os.remove(p)
            state["mode"] = target_mode
            new_conn = connect(resolved_db)
            _init_for_mode(new_conn, target_mode)
            state["conn"] = new_conn
        with crash_lock:
            crash_state["point"] = "none"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        get_conn()
        try:
            yield
        finally:
            with conn_lock:
                conn = state["conn"]
                if conn is not None:
                    conn.close()
                    state["conn"] = None

    app = FastAPI(title=f"payrecon-bank-{resolved_node}", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health", response_model=HealthResponse)
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "bank",
            "node": resolved_node,
            "role": resolved_role,
            "mode": str(state["mode"]),
            "pid": os.getpid(),
            "uptime": round(time.monotonic() - started_at, 3),
        }

    @app.post("/internal/prepare", response_model=PrepareResponse)
    def internal_prepare(req: PrepareRequest) -> dict[str, Any]:
        try:
            return ledger.prepare(
                get_conn(),
                txn_id=req.txn_id,
                side=req.side,
                account_id=req.account_id,
                amount_paise=req.amount_paise,
                request_hash=req.request_hash,
            )
        except ledger.BankConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

    @app.post("/internal/commit", response_model=CommitResponse)
    def internal_commit(req: CommitRequest) -> dict[str, Any]:
        try:
            result = ledger.commit(get_conn(), txn_id=req.txn_id)
        except ledger.BankConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        if not result.get("already_committed") and consume_crashpoint(
            "after_commit_before_reply"
        ):
            print(
                f"[bank:{resolved_node}] CHAOS CRASH after_commit_before_reply "
                f"txn_id={req.txn_id}",
                flush=True,
            )
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(137)
        return result

    @app.post("/internal/abort", response_model=AbortResponse)
    def internal_abort(req: AbortRequest) -> dict[str, Any]:
        try:
            return ledger.abort(get_conn(), txn_id=req.txn_id, reason=req.reason)
        except ledger.BankConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

    @app.get("/accounts", response_model=list[AccountRecord])
    def get_accounts() -> list[dict[str, Any]]:
        return ledger.list_accounts(get_conn())

    @app.get("/ledger", response_model=list[LedgerEntryRecord])
    def get_ledger() -> list[dict[str, Any]]:
        return ledger.list_ledger_entries(get_conn())

    @app.get("/ops", response_model=list[OpRecord])
    def get_ops() -> list[dict[str, Any]]:
        return ledger.list_ops(get_conn())

    @app.get("/audit", response_model=AuditResponse)
    def get_audit() -> dict[str, Any]:
        return ledger.get_audit_report(get_conn())

    @app.get("/snapshot", response_model=BankSnapshot)
    def get_snapshot() -> dict[str, Any]:
        return ledger.get_snapshot(
            get_conn(),
            node_name=resolved_node,
            node_role=resolved_role,
        )

    @app.post(
        "/internal/naive/apply",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: baseline naive apply endpoint without ops deduplication",
    )
    def internal_naive_apply(req: NaiveApplyRequest) -> dict[str, Any]:
        result = bank_naive.apply_naive(
            get_conn(),
            txn_id=req.txn_id,
            side=req.side,
            account_id=req.account_id,
            amount_paise=req.amount_paise,
        )
        if result.get("status") == "APPLIED" and consume_crashpoint(
            "after_commit_before_reply"
        ):
            print(
                f"[bank:{resolved_node}] CHAOS CRASH naive after_commit_before_reply "
                f"txn_id={req.txn_id}",
                flush=True,
            )
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(137)
        return result

    @app.post(
        "/_admin/reset",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: wipe DB and re-initialize in naive or resilient mode",
    )
    def admin_reset(mode: Literal["naive", "resilient"] | None = None) -> dict[str, Any]:
        target_mode = mode or str(state["mode"])
        reset_db(target_mode)
        return {
            "simulation_only": True,
            "node": resolved_node,
            "role": resolved_role,
            "mode": target_mode,
            "reset": True,
        }

    @app.post(
        "/_admin/seed",
        response_model=SeedResponse,
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: idempotently seed bank accounts",
    )
    def admin_seed(req: SeedRequest | None = None) -> dict[str, Any]:
        specs = (
            [spec.model_dump() for spec in req.accounts]
            if req is not None and req.accounts is not None
            else ledger.default_seed_accounts(resolved_role)
        )
        inserted, total = ledger.seed_accounts(get_conn(), specs)
        return {
            "simulation_only": True,
            "node": resolved_node,
            "role": resolved_role,
            "inserted": inserted,
            "total_accounts": total,
        }

    @app.post(
        "/_chaos/crashpoint",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: arm one-shot process crash point",
    )
    def chaos_crashpoint(req: BankCrashPointRequest) -> dict[str, Any]:
        with crash_lock:
            crash_state["point"] = req.point
        return {
            "simulation_only": True,
            "node": resolved_node,
            "point": req.point,
        }

    @app.post(
        "/_chaos/force-abort/{txn_id}",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: force-abort a PREPARED op for split-outcome tests",
    )
    def chaos_force_abort(txn_id: str) -> dict[str, Any]:
        try:
            return ledger.force_abort(get_conn(), txn_id=txn_id)
        except ledger.BankConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

    return app


app = create_app()
