"""Outbox dispatcher and deadline sweeper for the switch coordinator."""

from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
import sys
from typing import Callable

import httpx

from services.switch import lifecycle

BACKOFF_SCHEDULE_SECONDS = (0.3, 0.7, 1.5, 3.0, 6.0)
MAX_ATTEMPTS = len(BACKOFF_SCHEDULE_SECONDS)
POLL_INTERVAL_SECONDS = 0.05
DEADLINE_SWEEP_INTERVAL_SECONDS = 0.5
REQUEST_TIMEOUT_SECONDS = 2.0
PARKED_REDRIVE_INTERVAL_S = float(os.environ.get("PARKED_REDRIVE_INTERVAL_S", "60.0"))
PARKED_MAX_AGE_S = float(os.environ.get("PARKED_MAX_AGE_S", "3600.0"))


def build_default_target_urls() -> dict[str, str]:
    return {
        "issuer": os.environ.get("ISSUER_URL", "http://issuer:8002").rstrip("/"),
        "acquirer": os.environ.get("ACQUIRER_URL", "http://acquirer:8003").rstrip("/"),
    }


class SwitchDispatcher:
    """Single background async loop delivering outbox rows and sweeping deadlines."""

    def __init__(
        self,
        get_conn: Callable[[], sqlite3.Connection],
        *,
        target_urls: dict[str, str] | None = None,
        proxy_base_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        crash_hook: Callable[[str], bool] | None = None,
        enabled_check: Callable[[], bool] | None = None,
    ) -> None:
        self._get_conn = get_conn
        self._target_urls = {
            k: v.rstrip("/")
            for k, v in (target_urls or build_default_target_urls()).items()
        }
        env_proxy = os.environ.get("CHAOS_PROXY_URL") or os.environ.get(
            "INTER_SERVICE_BASE_URL"
        )
        raw_proxy = proxy_base_url if proxy_base_url is not None else env_proxy
        self._proxy_base_url = raw_proxy.rstrip("/") if raw_proxy else None
        self._external_client = http_client
        self._request_timeout = request_timeout
        self._max_attempts = max_attempts
        self._crash_hook = crash_hook
        self._enabled_check = enabled_check
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    def _resolve_url(self, target: str, verb: str) -> str:
        if self._proxy_base_url:
            return f"{self._proxy_base_url}/to/{target}/internal/{verb}"
        base = self._target_urls.get(target)
        if not base:
            raise ValueError(f"unknown bank target: {target}")
        return f"{base}/internal/{verb}"

    def _next_backoff_iso(self, attempts: int) -> str:
        idx = min(max(attempts - 1, 0), len(BACKOFF_SCHEDULE_SECONDS) - 1)
        base = BACKOFF_SCHEDULE_SECONDS[idx]
        jitter = random.uniform(0.0, 0.1 * base)
        return lifecycle.iso_after(base + jitter)

    def _infer_side(self, row: dict[str, object]) -> str:
        target = str(row["target"])
        payload = json.loads(str(row["payload"]))
        if "side" in payload:
            return str(payload["side"])
        if target == str(row["debit_node"]):
            return "DEBIT"
        return "CREDIT"

    def wake(self) -> None:
        """Signal the loop to poll immediately after a new write."""
        self._wake_event.set()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="switch-dispatcher")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
            self._task = None

    async def dispatch_once(self, client: httpx.AsyncClient | None = None) -> int:
        """Process currently due outbox messages sequentially in ``id ASC`` order."""
        conn = self._get_conn()
        rows = lifecycle.list_pending_outbox(conn, limit=50)
        if not rows:
            return 0

        owns_client = client is None and self._external_client is None
        active_client = (
            client
            if client is not None
            else (
                self._external_client
                if self._external_client is not None
                else httpx.AsyncClient(timeout=self._request_timeout)
            )
        )
        processed = 0
        try:
            for row in rows:
                # Re-check status in case an earlier row in this batch cancelled it.
                current = conn.execute(
                    "SELECT status FROM outbox WHERE id = ?", (int(row["id"]),)
                ).fetchone()
                if current is None or str(current["status"]) != "PENDING":
                    continue

                await self._send_row(active_client, conn, row)
                processed += 1
        finally:
            if owns_client:
                await active_client.aclose()
        return processed

    async def _send_row(
        self,
        client: httpx.AsyncClient,
        conn: sqlite3.Connection,
        row: dict[str, object],
    ) -> None:
        outbox_id = int(row["id"])
        txn_id = str(row["txn_id"])
        target = str(row["target"])
        verb = str(row["verb"])
        attempts = int(row["attempts"])
        side = self._infer_side(row)
        payload = json.loads(str(row["payload"]))
        client_ref = str(row["client_ref"] or "")

        # Transition INITIATED -> PENDING and set sent_any=1 BEFORE first send.
        lifecycle.mark_dispatched(conn, txn_id)

        url = self._resolve_url(target, verb)
        headers = {
            "X-Source": "switch",
            "X-Leg": side,
            "X-Client-Ref": client_ref,
            "X-Attempt": str(attempts + 1),
        }

        try:
            resp = await client.post(
                url,
                json=payload,
                headers=headers,
                timeout=self._request_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            new_attempts = attempts + 1
            lifecycle.record_retry_or_park(
                conn,
                outbox_id=outbox_id,
                attempts=new_attempts,
                next_attempt_at=self._next_backoff_iso(new_attempts),
                error=f"{type(exc).__name__}: {exc}",
                max_attempts=self._max_attempts,
            )
            return

        if resp.status_code == 200:
            body = resp.json()
            if verb == "prepare":
                payment = lifecycle.record_prepare_result(
                    conn,
                    txn_id=txn_id,
                    side=side,
                    bank_status=str(body["status"]),
                    reason=body.get("reason"),
                    outbox_id=outbox_id,
                )
                if (
                    payment.get("decision") == "COMMIT"
                    and self._crash_hook is not None
                    and self._crash_hook("after_decision_before_dispatch")
                ):
                    print(
                        f"[switch] CHAOS CRASH after_decision_before_dispatch "
                        f"txn_id={txn_id}",
                        flush=True,
                    )
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os._exit(137)
            else:
                lifecycle.record_final_ack(
                    conn,
                    txn_id=txn_id,
                    side=side,
                    verb=verb,
                    outbox_id=outbox_id,
                )
            return

        if resp.status_code == 409:
            lifecycle.record_conflict(
                conn,
                txn_id=txn_id,
                verb=verb,
                side=side,
                detail=f"HTTP 409: {resp.text[:300]}",
                outbox_id=outbox_id,
            )
            return

        # Any other non-200 (e.g. 5xx from proxy drop/partition) -> retry with backoff.
        new_attempts = attempts + 1
        lifecycle.record_retry_or_park(
            conn,
            outbox_id=outbox_id,
            attempts=new_attempts,
            next_attempt_at=self._next_backoff_iso(new_attempts),
            error=f"HTTP {resp.status_code}: {resp.text[:200]}",
            max_attempts=self._max_attempts,
        )

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_sweep = loop.time() + DEADLINE_SWEEP_INTERVAL_SECONDS
        next_parked_sweep = loop.time() + PARKED_REDRIVE_INTERVAL_S
        async with httpx.AsyncClient(timeout=self._request_timeout) as own_client:
            client = self._external_client or own_client
            while not self._stop_event.is_set():
                if self._enabled_check is not None and not self._enabled_check():
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        pass
                    continue
                try:
                    sent = await self.dispatch_once(client)
                    now = loop.time()
                    if now >= next_sweep:
                        lifecycle.sweep_expired_deadlines(self._get_conn())
                        next_sweep = now + DEADLINE_SWEEP_INTERVAL_SECONDS
                    if now >= next_parked_sweep:
                        lifecycle.sweep_parked_outbox(
                            self._get_conn(),
                            interval_s=PARKED_REDRIVE_INTERVAL_S,
                            max_age_s=PARKED_MAX_AGE_S,
                        )
                        next_parked_sweep = now + PARKED_REDRIVE_INTERVAL_S
                except Exception as exc:  # noqa: BLE001
                    print(f"[switch-dispatcher] error: {exc}", flush=True)
                    sent = 0

                if sent > 0:
                    continue

                self._wake_event.clear()
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=POLL_INTERVAL_SECONDS,
                    )
                except asyncio.TimeoutError:
                    pass
