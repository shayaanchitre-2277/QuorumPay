"""Chaos fault-injection proxy, rule/schedule API, and non-faulted Cockpit pass-through.

SIMULATION ONLY: carries inter-service HTTP traffic, injects configured faults,
and forwards Cockpit UI requests without applying chaos rules.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.chaos.rules import RuleEngine, extract_verb

SAFE_PNG_RE = re.compile(r"^[A-Za-z0-9._-]+\.png$")
RESERVED_PREFIXES = (
    "to/",
    "cockpit-api/",
    "rules",
    "schedule",
    "events",
    "bench-results",
    "bench-charts",
    "health",
    "docs",
    "openapi.json",
    "redoc",
)

HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)
PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


class RuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "partition", "delay_response", "drop_request", "drop_response", "duplicate"
    ]
    source: str | None = None
    target: str | None = None
    verb: Literal["prepare", "commit", "abort", "apply", "any"] = "any"
    between: list[str] | None = None
    ms: int | None = Field(default=None, ge=0)
    times: int | None = Field(default=None, ge=1)
    count: int | None = Field(default=None, ge=1)
    ttl_s: float | None = Field(default=None, gt=0)


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    seed: str = "1"
    drop_request_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    drop_response_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    delay_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    delay_ms: int = Field(default=500, ge=0)


def _default_targets() -> dict[str, str]:
    return {
        "switch": os.environ.get("SWITCH_URL", "http://switch:8001").rstrip("/"),
        "issuer": os.environ.get("ISSUER_URL", "http://issuer:8002").rstrip("/"),
        "acquirer": os.environ.get("ACQUIRER_URL", "http://acquirer:8003").rstrip("/"),
        "reconciler": os.environ.get("RECONCILER_URL", "http://reconciler:8004").rstrip("/"),
    }


def _default_cockpit_targets() -> dict[str, str]:
    base = _default_targets()
    base.update(
        {
            "sup-switch": os.environ.get("SWITCH_CONTROL_URL", "http://switch:9001").rstrip("/"),
            "sup-issuer": os.environ.get("ISSUER_CONTROL_URL", "http://issuer:9002").rstrip("/"),
            "sup-acquirer": os.environ.get("ACQUIRER_CONTROL_URL", "http://acquirer:9003").rstrip("/"),
        }
    )
    return base


def _filter_headers(raw_headers: Any) -> dict[str, str]:
    return {
        k: v for k, v in raw_headers.items() if k.lower() not in HOP_BY_HOP_HEADERS
    }


def _to_fastapi_response(upstream: httpx.Response) -> Response:
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_filter_headers(upstream.headers),
    )


def create_app(
    *,
    node_name: str | None = None,
    mode: str | None = None,
    targets: dict[str, str] | None = None,
    cockpit_targets: dict[str, str] | None = None,
    http_client: httpx.AsyncClient | None = None,
    static_dir: Path | None = None,
) -> FastAPI:
    resolved_node = node_name or os.environ.get("NODE_NAME", "chaos")
    resolved_mode = mode or os.environ.get("MODE", "resilient")
    resolved_targets = {k: v.rstrip("/") for k, v in (targets or _default_targets()).items()}
    resolved_cockpit = {
        k: v.rstrip("/") for k, v in (cockpit_targets or _default_cockpit_targets()).items()
    }
    started_at = time.monotonic()
    engine = RuleEngine(max_events=500)
    client_holder: dict[str, httpx.AsyncClient | None] = {"client": http_client}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        owns = client_holder["client"] is None
        if owns:
            client_holder["client"] = httpx.AsyncClient(timeout=15.0)
        try:
            yield
        finally:
            if owns and client_holder["client"] is not None:
                await client_holder["client"].aclose()
                client_holder["client"] = None

    app = FastAPI(title="payrecon-chaos", lifespan=lifespan)
    app.state.engine = engine
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    async def get_client() -> httpx.AsyncClient:
        if client_holder["client"] is None:
            client_holder["client"] = httpx.AsyncClient(timeout=15.0)
        return client_holder["client"]

    async def forward(
        *,
        base_url: str,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> httpx.Response:
        client = await get_client()
        url = f"{base_url}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{query}"
        return await client.request(
            method=method,
            url=url,
            headers=headers,
            content=body,
            timeout=15.0,
        )

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "chaos",
            "node": resolved_node,
            "mode": resolved_mode,
            "pid": os.getpid(),
            "uptime": round(time.monotonic() - started_at, 3),
        }

    # --- Chaos rule CRUD (SIMULATION ONLY) ---
    @app.get("/rules", tags=["SIMULATION ONLY"])
    def get_rules() -> dict[str, Any]:
        return {"simulation_only": True, "rules": engine.list_rules()}

    @app.post("/rules", tags=["SIMULATION ONLY"], status_code=201)
    def post_rule(req: RuleCreateRequest) -> dict[str, Any]:
        try:
            return engine.add_rule(req.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/rules/{rule_id}", tags=["SIMULATION ONLY"])
    def delete_rule(rule_id: str) -> dict[str, Any]:
        deleted = engine.delete_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"rule {rule_id} not found")
        return {"simulation_only": True, "deleted": True, "id": rule_id}

    @app.post("/rules/clear", tags=["SIMULATION ONLY"])
    def clear_rules() -> dict[str, Any]:
        return {"simulation_only": True, "cleared": engine.clear_rules()}

    # --- Deterministic seeded fault schedule (SIMULATION ONLY) ---
    @app.get("/schedule", tags=["SIMULATION ONLY"])
    def get_schedule() -> dict[str, Any]:
        return engine.get_schedule()

    @app.post("/schedule", tags=["SIMULATION ONLY"])
    def post_schedule(req: ScheduleRequest) -> dict[str, Any]:
        try:
            return engine.set_schedule(req.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/schedule/clear", tags=["SIMULATION ONLY"])
    def clear_schedule() -> dict[str, Any]:
        return engine.clear_schedule()

    # --- Bounded fault event ring buffer ---
    @app.get("/events", tags=["SIMULATION ONLY"])
    def get_events(limit: int = 200) -> dict[str, Any]:
        return {"simulation_only": True, "events": engine.list_events(limit=limit)}

    @app.post("/events/clear", tags=["SIMULATION ONLY"])
    def clear_events() -> dict[str, Any]:
        return {"simulation_only": True, "cleared": engine.clear_events()}

    # --- Faulted inter-service proxy ---
    @app.api_route("/to/{target}/{path:path}", methods=PROXY_METHODS, tags=["SIMULATION ONLY"])
    async def proxy_faulted(target: str, path: str, request: Request) -> Response:
        tgt = target.lower()
        base_url = resolved_targets.get(tgt)
        if not base_url:
            raise HTTPException(status_code=404, detail=f"unknown target '{target}'")

        source = request.headers.get("x-source", "unknown").lower()
        verb = extract_verb(path)
        body = await request.body()
        fwd_headers = _filter_headers(request.headers)
        query = request.url.query

        matched = engine.match(
            source=source,
            target=tgt,
            verb=verb,
            headers=dict(request.headers),
        )
        actions = {m["action"]: m for m in matched}

        # Short-circuit drops/partitions BEFORE forwarding to target.
        for block_action in ("partition", "drop_request"):
            if block_action in actions:
                rule_info = actions[block_action]
                engine.record_event(
                    {
                        "action": block_action,
                        "origin": rule_info.get("origin", "rule"),
                        "rule_id": rule_info.get("id"),
                        "source": source,
                        "target": tgt,
                        "verb": verb,
                        "path": path,
                        "client_ref": request.headers.get("x-client-ref", ""),
                        "attempt": request.headers.get("x-attempt", ""),
                        "status_code": 503,
                    }
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": block_action,
                        "simulation_only": True,
                        "source": source,
                        "target": tgt,
                        "verb": verb,
                    },
                )

        # Forward request (1x normally, or Nx for duplicate).
        times = int(actions["duplicate"]["times"]) if "duplicate" in actions else 1
        if "duplicate" in actions:
            dup_info = actions["duplicate"]
            engine.record_event(
                {
                    "action": "duplicate",
                    "origin": dup_info.get("origin", "rule"),
                    "rule_id": dup_info.get("id"),
                    "source": source,
                    "target": tgt,
                    "verb": verb,
                    "path": path,
                    "times": times,
                    "client_ref": request.headers.get("x-client-ref", ""),
                    "attempt": request.headers.get("x-attempt", ""),
                }
            )

        upstream_resp: httpx.Response | None = None
        last_valid_resp: httpx.Response | None = None
        last_error: Exception | None = None
        for _ in range(times):
            try:
                resp = await forward(
                    base_url=base_url,
                    method=request.method,
                    path=path,
                    query=query,
                    headers=fwd_headers,
                    body=body,
                )
                upstream_resp = resp
                if 200 <= resp.status_code < 300:
                    last_valid_resp = resp
            except Exception as exc:  # noqa: BLE001
                last_error = exc

        chosen = last_valid_resp if last_valid_resp is not None else upstream_resp
        if chosen is None:
            return JSONResponse(
                status_code=502,
                content={
                    "error": "upstream_unreachable",
                    "target": tgt,
                    "detail": str(last_error),
                },
            )

        if "delay_response" in actions:
            delay_info = actions["delay_response"]
            delay_ms = int(delay_info.get("ms", 0))
            engine.record_event(
                {
                    "action": "delay_response",
                    "origin": delay_info.get("origin", "rule"),
                    "rule_id": delay_info.get("id"),
                    "source": source,
                    "target": tgt,
                    "verb": verb,
                    "path": path,
                    "ms": delay_ms,
                    "client_ref": request.headers.get("x-client-ref", ""),
                    "attempt": request.headers.get("x-attempt", ""),
                }
            )
            await asyncio.sleep(delay_ms / 1000.0)

        if "drop_response" in actions:
            drop_info = actions["drop_response"]
            engine.record_event(
                {
                    "action": "drop_response",
                    "origin": drop_info.get("origin", "rule"),
                    "rule_id": drop_info.get("id"),
                    "source": source,
                    "target": tgt,
                    "verb": verb,
                    "path": path,
                    "client_ref": request.headers.get("x-client-ref", ""),
                    "attempt": request.headers.get("x-attempt", ""),
                    "upstream_status": chosen.status_code,
                    "status_code": 504,
                }
            )
            return JSONResponse(
                status_code=504,
                content={
                    "error": "drop_response",
                    "simulation_only": True,
                    "source": source,
                    "target": tgt,
                    "verb": verb,
                },
            )

        return _to_fastapi_response(chosen)

    # --- Non-faulted Cockpit pass-through (zero chaos rules) ---
    @app.api_route("/cockpit-api/{target}/{path:path}", methods=PROXY_METHODS)
    async def proxy_cockpit(target: str, path: str, request: Request) -> Response:
        tgt = target.lower()
        base_url = resolved_cockpit.get(tgt)
        if not base_url:
            raise HTTPException(
                status_code=404, detail=f"unknown cockpit target '{target}'"
            )
        body = await request.body()
        try:
            resp = await forward(
                base_url=base_url,
                method=request.method,
                path=path,
                query=request.url.query,
                headers=_filter_headers(request.headers),
                body=body,
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={
                    "error": "upstream_unreachable",
                    "target": tgt,
                    "detail": str(exc),
                },
            )
        return _to_fastapi_response(resp)

    # --- Committed benchmark results & charts (read-only) ---
    bench_dir = Path(__file__).resolve().parents[2] / "bench" / "results"

    @app.get("/bench-results")
    def get_bench_results() -> dict[str, Any]:
        csv_path = bench_dir / "benchmark_summary.csv"
        raw_path = bench_dir / "benchmark_raw.json"
        if not csv_path.exists() and not raw_path.exists():
            raise HTTPException(
                status_code=404, detail="No benchmark results found in bench/results/"
            )
        summary_rows: list[dict[str, str]] = []
        if csv_path.exists():
            with csv_path.open("r", encoding="utf-8") as f:
                summary_rows = list(csv.DictReader(f))
        raw_data: dict[str, Any] | None = None
        if raw_path.exists():
            raw_data = json.loads(raw_path.read_text(encoding="utf-8"))
        charts = sorted(
            p.name for p in bench_dir.glob("*.png") if SAFE_PNG_RE.match(p.name)
        )
        return {
            "available": True,
            "summary": summary_rows,
            "raw": raw_data,
            "charts": charts,
        }

    @app.get("/bench-charts/{filename}")
    def get_bench_chart(filename: str) -> Response:
        if not SAFE_PNG_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid chart filename")
        target = (bench_dir / filename).resolve()
        if not target.is_file() or target.parent != bench_dir.resolve():
            raise HTTPException(status_code=404, detail=f"Chart '{filename}' not found")
        return FileResponse(str(target), media_type="image/png")

    # Static SPA serving for Phase 7 (cockpit/dist), keeping API routes intact.
    dist_dir = (
        static_dir or (Path(__file__).resolve().parents[2] / "cockpit" / "dist")
    ).resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_cockpit_spa(full_path: str) -> Response:
        if any(
            full_path == prefix or full_path.startswith(prefix)
            for prefix in RESERVED_PREFIXES
        ):
            raise HTTPException(status_code=404, detail="Not found")
        if not dist_dir.is_dir():
            return JSONResponse(
                status_code=200,
                content={
                    "service": "payrecon-chaos",
                    "cockpit_built": False,
                    "hint": "Build cockpit/dist to serve the QuorumPay UI here.",
                },
            )
        if full_path:
            candidate = (dist_dir / full_path).resolve()
            if (
                candidate.is_file()
                and str(candidate).startswith(str(dist_dir))
            ):
                return FileResponse(str(candidate))
        index_file = dist_dir / "index.html"
        if index_file.is_file():
            return FileResponse(str(index_file), media_type="text/html")
        raise HTTPException(status_code=404, detail="index.html not found")

    return app


app = create_app()
