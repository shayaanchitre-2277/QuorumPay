"""Deterministic seeding script for fictional issuer and acquirer accounts.

SIMULATION ONLY: seeds synthetic test data (cust-01..cust-20 on issuer,
merch-01..merch-05 on acquirer, plus CLEARING on both).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.db import connect  # noqa: E402
from services.bank import ledger  # noqa: E402


def build_issuer_seed() -> list[dict[str, Any]]:
    """Return fictional customer accounts (cust-01..cust-20) plus CLEARING."""
    return ledger.default_seed_accounts("ISSUER")


def build_acquirer_seed() -> list[dict[str, Any]]:
    """Return fictional merchant accounts (merch-01..merch-05) plus CLEARING."""
    return ledger.default_seed_accounts("ACQUIRER")


def seed_sqlite_db(db_path: str | Path, role: str) -> tuple[int, int]:
    """Seed a bank SQLite database file directly."""
    conn = connect(db_path)
    try:
        ledger.init_bank_db(conn)
        return ledger.seed_accounts(conn, ledger.default_seed_accounts(role))
    finally:
        conn.close()


def seed_http(url: str, accounts: list[dict[str, Any]]) -> dict[str, Any]:
    """Seed a running bank node via POST /_admin/seed."""
    resp = httpx.post(
        f"{url.rstrip('/')}/_admin/seed",
        json={"accounts": accounts},
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SIMULATION ONLY: Seed fictional issuer and acquirer accounts."
    )
    parser.add_argument("--issuer-url", default="http://localhost:8002")
    parser.add_argument("--acquirer-url", default="http://localhost:8003")
    parser.add_argument(
        "--issuer-db",
        default=None,
        help="Optional path to seed issuer SQLite DB directly instead of HTTP.",
    )
    parser.add_argument(
        "--acquirer-db",
        default=None,
        help="Optional path to seed acquirer SQLite DB directly instead of HTTP.",
    )
    args = parser.parse_args(argv)

    if args.issuer_db or args.acquirer_db:
        if args.issuer_db:
            inserted, total = seed_sqlite_db(args.issuer_db, "ISSUER")
            print(f"issuer DB seeded: inserted={inserted} total={total} ({args.issuer_db})")
        if args.acquirer_db:
            inserted, total = seed_sqlite_db(args.acquirer_db, "ACQUIRER")
            print(f"acquirer DB seeded: inserted={inserted} total={total} ({args.acquirer_db})")
        return 0

    issuer_res = seed_http(args.issuer_url, build_issuer_seed())
    acquirer_res = seed_http(args.acquirer_url, build_acquirer_seed())
    print(f"issuer HTTP seeded: {issuer_res}")
    print(f"acquirer HTTP seeded: {acquirer_res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
