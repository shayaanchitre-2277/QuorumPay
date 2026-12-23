"""SQLite connection factory and serialized BEGIN IMMEDIATE write transactions."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# Per-process lock serializing writers before SQLite BEGIN IMMEDIATE.
# SQLite itself handles cross-process locking via BEGIN IMMEDIATE + busy_timeout.
_WRITE_LOCK = threading.Lock()


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing Z."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured for durable WAL operation.

    Connections use ``isolation_level=None`` (autocommit) so ``write_tx`` has
    explicit, deterministic control over ``BEGIN IMMEDIATE`` / ``COMMIT`` /
    ``ROLLBACK``.
    """
    path_str = str(db_path)
    if path_str != ":memory:" and not path_str.startswith("file:"):
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        path_str,
        timeout=10.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row

    # Set busy_timeout first so concurrent connections opening a fresh DB
    # wait cleanly during WAL mode initialization.
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    with _WRITE_LOCK:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    return conn


def init_schema(conn: sqlite3.Connection, schema_path: str | Path) -> None:
    """Apply a SQL schema file idempotently to *conn*."""
    sql = Path(schema_path).read_text(encoding="utf-8")
    with _WRITE_LOCK:
        conn.executescript(sql)


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute a block inside a locked ``BEGIN IMMEDIATE`` transaction.

    Never hold this context manager across network calls.
    """
    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
