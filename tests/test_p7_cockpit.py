"""Phase 7 tests: Cockpit SPA serving (image-baked), bench APIs, traversal guard, invariants API."""

from __future__ import annotations

import os
import re

import httpx

CHAOS_URL = os.environ.get("CHAOS_URL", "http://chaos:8100").rstrip("/")


def test_cockpit_spa_and_assets_served() -> None:
    r_root = httpx.get(f"{CHAOS_URL}/", timeout=10.0)
    assert r_root.status_code == 200
    assert "QuorumPay" in r_root.text

    js_match = re.search(r'src="(/assets/[^"]+\.js)"', r_root.text)
    css_match = re.search(r'href="(/assets/[^"]+\.css)"', r_root.text)
    assert js_match is not None and css_match is not None
    assert httpx.get(f"{CHAOS_URL}{js_match.group(1)}", timeout=10.0).status_code == 200
    assert httpx.get(f"{CHAOS_URL}{css_match.group(1)}", timeout=10.0).status_code == 200

    # Client-side route falls back cleanly to index.html
    r_spa = httpx.get(f"{CHAOS_URL}/review", timeout=10.0)
    assert r_spa.status_code == 200 and "QuorumPay" in r_spa.text


def test_bench_results_and_charts_with_traversal_guard() -> None:
    r_bench = httpx.get(f"{CHAOS_URL}/bench-results", timeout=10.0)
    assert r_bench.status_code == 200
    data = r_bench.json()
    assert data["available"] is True
    assert len(data["summary"]) >= 18
    assert "comparison_faults.png" in data["charts"]
    assert "comparison_latency.png" in data["charts"]

    for chart in ("comparison_faults.png", "comparison_latency.png"):
        rc = httpx.get(f"{CHAOS_URL}/bench-charts/{chart}", timeout=10.0)
        assert rc.status_code == 200
        assert rc.headers["content-type"].startswith("image/png")
        assert len(rc.content) > 10_000

    # Traversal and non-PNG requests are rejected cleanly
    assert httpx.get(f"{CHAOS_URL}/bench-charts/..%2F..%2Fetc%2Fpasswd", timeout=5.0).status_code in (400, 404)
    assert httpx.get(f"{CHAOS_URL}/bench-charts/secret.txt", timeout=5.0).status_code == 400
    r_norm = httpx.get(f"{CHAOS_URL}/bench-charts/../../etc/passwd", timeout=5.0)
    assert "root:" not in r_norm.text


def test_live_invariants_endpoint_structure() -> None:
    r_inv = httpx.get(f"{CHAOS_URL}/cockpit-api/reconciler/reconcile/invariants", timeout=10.0)
    assert r_inv.status_code == 200
    body = r_inv.json()
    assert body["partial"] is False
    inv = body["invariants"]
    for key in ("I1", "I2", "I3", "I4", "I5", "audit_chains"):
        assert key in inv
    for node in ("switch", "issuer", "acquirer"):
        assert node in inv["audit_chains"]
