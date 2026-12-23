"""Deterministic canonical JSON serialization and SHA-256 request hashing."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(obj: Any) -> str:
    """Serialize *obj* to deterministic compact JSON with sorted keys."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: str | bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of *data*."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def compute_request_hash(
    *,
    kind: str,
    debit_node: str,
    debit_account: str,
    credit_node: str,
    credit_account: str,
    amount_paise: int,
) -> str:
    """Compute SHA-256 fingerprint covering the logical payment instruction."""
    if not isinstance(amount_paise, int) or isinstance(amount_paise, bool):
        raise TypeError("amount_paise must be an int")
    payload = canonical_json(
        {
            "kind": kind,
            "debit_node": debit_node,
            "debit_account": debit_account,
            "credit_node": credit_node,
            "credit_account": credit_account,
            "amount_paise": amount_paise,
        }
    )
    return sha256_hex(payload)
