"""Lightweight PID 1 process supervisor with HTTP control plane.

Manages a single-worker uvicorn child process for switch, issuer, and acquirer
so chaos tooling can issue real SIGKILL / start / restart operations while the
container and its control server remain reachable.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

LOCALHOST_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")


class ChildSupervisor:
    """Thread-safe lifecycle manager for a single uvicorn child process."""

    def __init__(
        self,
        node_name: str,
        app_module: str,
        app_port: int,
        control_port: int,
    ) -> None:
        self.node_name = node_name
        self.app_module = app_module
        self.app_port = app_port
        self.control_port = control_port

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._started_at: float | None = None
        self._last_exit_code: int | None = None

    def _refresh_locked(self) -> None:
        if self._proc is None:
            return
        exit_code = self._proc.poll()
        if exit_code is not None:
            self._last_exit_code = exit_code
            self._proc = None
            self._started_at = None

    def _wait_until_healthy(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{self.app_port}/health"
        while time.monotonic() < deadline:
            with self._lock:
                self._refresh_locked()
                if self._proc is None:
                    return False
            try:
                with urllib.request.urlopen(url, timeout=0.5) as resp:
                    if resp.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            running = self._proc is not None
            pid = self._proc.pid if running and self._proc is not None else None
            uptime = (
                round(time.monotonic() - self._started_at, 3)
                if running and self._started_at is not None
                else 0.0
            )
            return {
                "node": self.node_name,
                "pid": pid,
                "running": running,
                "uptime": uptime,
                "app_module": self.app_module,
                "app_port": self.app_port,
                "control_port": self.control_port,
                "supervisor_pid": os.getpid(),
                "last_exit_code": self._last_exit_code,
            }

    def start(self, wait_healthy: bool = True, timeout: float = 10.0) -> dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            already_running = self._proc is not None
            if not already_running:
                cmd = [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    self.app_module,
                    "--host",
                    "0.0.0.0",
                    "--port",
                    str(self.app_port),
                    "--workers",
                    "1",
                ]
                self._proc = subprocess.Popen(cmd, start_new_session=True)
                self._started_at = time.monotonic()
                print(
                    f"[supervisor:{self.node_name}] started child pid={self._proc.pid} "
                    f"module={self.app_module} port={self.app_port}",
                    flush=True,
                )

        healthy = self._wait_until_healthy(timeout=timeout) if wait_healthy else None
        payload = self.status()
        payload["action"] = "start"
        payload["already_running"] = already_running
        if healthy is not None:
            payload["healthy"] = healthy
        return payload

    def kill(self) -> dict[str, Any]:
        killed_pid: int | None = None
        with self._lock:
            self._refresh_locked()
            if self._proc is not None:
                proc = self._proc
                killed_pid = proc.pid
                try:
                    if hasattr(signal, "SIGKILL"):
                        os.kill(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    self._last_exit_code = proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self._last_exit_code = proc.poll()
                self._proc = None
                self._started_at = None
                print(
                    f"[supervisor:{self.node_name}] killed child pid={killed_pid} "
                    f"exit_code={self._last_exit_code}",
                    flush=True,
                )

        payload = self.status()
        payload["action"] = "kill"
        payload["killed_pid"] = killed_pid
        return payload

    def restart(self, wait_healthy: bool = True, timeout: float = 10.0) -> dict[str, Any]:
        kill_result = self.kill()
        start_result = self.start(wait_healthy=wait_healthy, timeout=timeout)
        start_result["action"] = "restart"
        start_result["killed_pid"] = kill_result["killed_pid"]
        return start_result

    def shutdown_graceful(self) -> None:
        with self._lock:
            self._refresh_locked()
            if self._proc is None:
                return
            proc = self._proc
            try:
                proc.terminate()
                self._last_exit_code = proc.wait(timeout=5.0)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    self._last_exit_code = proc.wait(timeout=3.0)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
            finally:
                self._proc = None
                self._started_at = None


def make_handler(supervisor: ChildSupervisor) -> type[BaseHTTPRequestHandler]:
    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            print(
                f"[supervisor:{supervisor.node_name}] {self.address_string()} - {format % args}",
                flush=True,
            )

        def _set_cors_headers(self) -> None:
            origin = self.headers.get("Origin", "")
            if origin and LOCALHOST_ORIGIN_RE.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            else:
                self.send_header("Access-Control-Allow-Origin", "http://localhost")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Allow-Credentials", "true")

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._set_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/status":
                self._send_json(200, supervisor.status())
                return
            self._send_json(404, {"error": "not_found", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/kill":
                self._send_json(200, supervisor.kill())
                return
            if path == "/start":
                self._send_json(200, supervisor.start(wait_healthy=True, timeout=10.0))
                return
            if path == "/restart":
                self._send_json(200, supervisor.restart(wait_healthy=True, timeout=10.0))
                return
            self._send_json(404, {"error": "not_found", "path": path})

    return ControlHandler


def main() -> None:
    node_name = os.environ.get("NODE_NAME", "node")
    app_module = os.environ["APP_MODULE"]
    app_port = int(os.environ["APP_PORT"])
    control_port = int(os.environ["CONTROL_PORT"])

    supervisor = ChildSupervisor(
        node_name=node_name,
        app_module=app_module,
        app_port=app_port,
        control_port=control_port,
    )
    server = ThreadingHTTPServer(("0.0.0.0", control_port), make_handler(supervisor))
    server.daemon_threads = True

    shutdown_started = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        print(
            f"[supervisor:{node_name}] received signal {signum}, shutting down",
            flush=True,
        )
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    supervisor.start(wait_healthy=False)
    print(
        f"[supervisor:{node_name}] control server listening on :{control_port} "
        f"(supervisor_pid={os.getpid()})",
        flush=True,
    )

    try:
        server.serve_forever()
    finally:
        supervisor.shutdown_graceful()
        server.server_close()


if __name__ == "__main__":
    main()
