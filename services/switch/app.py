"""Switch coordinator service — Phase 2 durable saga & outbox dispatcher."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from common.db import connect
from common.models import (
    AuditResponse,
    HealthResponse,
    PaymentRequest,
    PaymentResponse,
)
from services.switch import lifecycle
from services.switch import naive as switch_naive
from services.switch.dispatcher import SwitchDispatcher, build_default_target_urls


class ReconApplyRequest(BaseModel):
    txn_id: str
    action: str
    side: str | None = None
    note: str | None = None


class SwitchCrashPointRequest(BaseModel):
    point: Literal["after_decision_before_dispatch", "none"]


class ReversalRequest(BaseModel):
    client_id: str = "default"
    client_ref: str | None = None


class FlagReviewRequest(BaseModel):
    note: str | None = None


def create_app(
    *,
    db_path: str | None = None,
    node_name: str | None = None,
    mode: str | None = None,
    target_urls: dict[str, str] | None = None,
    proxy_base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    deadline_seconds: float = lifecycle.DEFAULT_DEADLINE_SECONDS,
    enable_dispatcher: bool = True,
) -> FastAPI:
    """Create a FastAPI switch app bound to a single SQLite database."""
    resolved_node = node_name or os.environ.get("NODE_NAME", "switch")
    resolved_mode = mode or os.environ.get("MODE", "resilient")
    resolved_db = db_path or os.environ.get("DB_PATH", "/data/switch.db")
    started_at = time.monotonic()

    conn_lock = threading.Lock()
    state: dict[str, Any] = {"conn": None, "mode": resolved_mode}
    crash_lock = threading.Lock()
    crash_state: dict[str, str] = {"point": "none"}
    resolved_proxy = (
        proxy_base_url
        if proxy_base_url is not None
        else (
            os.environ.get("CHAOS_PROXY_URL")
            or os.environ.get("INTER_SERVICE_BASE_URL")
        )
    )
    resolved_targets = {
        k: v.rstrip("/")
        for k, v in (target_urls or build_default_target_urls()).items()
    }

    def consume_crashpoint(expected: str) -> bool:
        with crash_lock:
            if crash_state["point"] == expected:
                crash_state["point"] = "none"
                return True
            return False

    def _init_for_mode(conn: sqlite3.Connection, target_mode: str) -> None:
        if target_mode == "naive":
            switch_naive.init_switch_naive_db(conn)
        else:
            lifecycle.init_switch_db(conn)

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

    dispatcher = SwitchDispatcher(
        get_conn,
        target_urls=resolved_targets,
        proxy_base_url=resolved_proxy,
        http_client=http_client,
        crash_hook=consume_crashpoint,
        enabled_check=lambda: str(state["mode"]) == "resilient",
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        get_conn()
        if enable_dispatcher:
            await dispatcher.start()
        try:
            yield
        finally:
            if enable_dispatcher:
                await dispatcher.stop()
            with conn_lock:
                conn = state["conn"]
                if conn is not None:
                    conn.close()
                    state["conn"] = None

    app = FastAPI(title="payrecon-switch", lifespan=lifespan)
    app.state.get_conn = get_conn
    app.state.dispatcher = dispatcher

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
            "service": "switch",
            "node": resolved_node,
            "mode": str(state["mode"]),
            "pid": os.getpid(),
            "uptime": round(time.monotonic() - started_at, 3),
        }

    @app.post("/payments", response_model=PaymentResponse, status_code=202)
    async def post_payments(
        req: PaymentRequest,
        response: Response,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        if str(state["mode"]) == "naive":
            payment = await switch_naive.process_naive_payment(
                get_conn(),
                debit_node=req.debit_node,
                debit_account=req.debit_account,
                credit_node=req.credit_node,
                credit_account=req.credit_account,
                amount_paise=req.amount_paise,
                client_id=req.client_id,
                client_ref=req.client_ref or idempotency_key,
                proxy_base_url=resolved_proxy,
                target_urls=resolved_targets,
            )
            response.status_code = 200
            return payment

        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key header is required",
            )
        try:
            payment, created = lifecycle.create_payment(
                get_conn(),
                kind=req.kind,
                debit_node=req.debit_node,
                debit_account=req.debit_account,
                credit_node=req.credit_node,
                credit_account=req.credit_account,
                amount_paise=req.amount_paise,
                client_id=req.client_id,
                idem_key=idempotency_key.strip(),
                client_ref=req.client_ref,
                original_txn_id=req.original_txn_id,
                deadline_seconds=deadline_seconds,
            )
        except lifecycle.IdempotencyConflictError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if created:
            response.status_code = 202
            dispatcher.wake()
        else:
            response.status_code = 200
        return payment

    @app.get("/payments", response_model=list[PaymentResponse])
    def get_payments() -> list[dict[str, Any]]:
        return lifecycle.list_payments(get_conn())

    @app.get("/payments/{txn_id}", response_model=PaymentResponse)
    def get_payment(txn_id: str) -> dict[str, Any]:
        try:
            return lifecycle.get_payment(get_conn(), txn_id)
        except lifecycle.NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/payments/{txn_id}/reverse", response_model=PaymentResponse, status_code=202)
    def post_reverse_payment(
        txn_id: str,
        response: Response,
        req: ReversalRequest | None = None,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(
                status_code=422, detail="Idempotency-Key header is required"
            )
        body = req or ReversalRequest()
        try:
            reversal, created = lifecycle.create_reversal(
                get_conn(),
                original_txn_id=txn_id,
                client_id=body.client_id,
                idem_key=idempotency_key.strip(),
                client_ref=body.client_ref,
                deadline_seconds=deadline_seconds,
            )
        except lifecycle.NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except lifecycle.IdempotencyConflictError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except lifecycle.IllegalTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        if created:
            response.status_code = 202
            dispatcher.wake()
        else:
            response.status_code = 200
        return reversal

    @app.get("/audit", response_model=AuditResponse)
    def get_audit() -> dict[str, Any]:
        return lifecycle.get_audit_report(get_conn())

    @app.get("/snapshot")
    def get_snapshot() -> dict[str, Any]:
        return lifecycle.get_snapshot(get_conn(), node_name=resolved_node)

    @app.post("/internal/redrive/{txn_id}")
    def internal_redrive(txn_id: str) -> dict[str, Any]:
        try:
            result = lifecycle.redrive_txn(get_conn(), txn_id)
        except lifecycle.NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        dispatcher.wake()
        return result

    @app.post("/internal/apply-recon")
    def internal_apply_recon(req: ReconApplyRequest) -> dict[str, Any]:
        try:
            result = lifecycle.apply_recon_action(
                get_conn(),
                txn_id=req.txn_id,
                action=req.action,
                side=req.side,
                note=req.note,
            )
        except lifecycle.NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        dispatcher.wake()
        return result

    @app.post("/internal/flag-review/{txn_id}")
    def internal_flag_review(
        txn_id: str, req: FlagReviewRequest | None = None
    ) -> dict[str, Any]:
        try:
            return lifecycle.flag_review(
                get_conn(), txn_id, note=(req.note if req else None)
            )
        except lifecycle.NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/_admin/reset",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: wipe DB and re-initialize in naive or resilient mode",
    )
    def admin_reset(mode: Literal["naive", "resilient"] | None = None) -> dict[str, Any]:
        target_mode = mode or str(state["mode"])
        reset_db(target_mode)
        if target_mode == "resilient":
            dispatcher.wake()
        return {
            "simulation_only": True,
            "node": resolved_node,
            "mode": target_mode,
            "reset": True,
        }

    @app.post(
        "/_chaos/crashpoint",
        tags=["SIMULATION ONLY"],
        summary="SIMULATION ONLY: arm one-shot process crash point",
    )
    def chaos_crashpoint(req: SwitchCrashPointRequest) -> dict[str, Any]:
        with crash_lock:
            crash_state["point"] = req.point
        return {
            "simulation_only": True,
            "node": resolved_node,
            "point": req.point,
        }

    return app


app = create_app()
