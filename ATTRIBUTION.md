# Attribution & Disclosures — QuorumPay

## Third-Party Open-Source Libraries & Tools

| Component | License | Purpose |
|---|---|---|
| [Python 3.11](https://www.python.org/) | PSF License | Runtime for all backend services, tests, and benchmarks |
| [FastAPI](https://fastapi.tiangolo.com/) (`0.115.6`) | MIT | HTTP API framework for `switch`, `bank`, `reconciler`, and `chaos` |
| [Uvicorn](https://www.uvicorn.org/) (`0.34.0`) | BSD-3-Clause | ASGI server run as single-worker child processes |
| [Pydantic](https://docs.pydantic.dev/) (`2.10.5`) | MIT | Strict v2 request/response schema validation |
| [HTTPX](https://www.python-httpx.org/) (`0.28.1`) | BSD-3-Clause | Async/sync HTTP client for outbox, proxy forwarding, and tests |
| [Pytest](https://pytest.org/) (`8.3.4`) & `pytest-asyncio` (`0.25.2`) | MIT | Unit, integration, crash, chaos, and reconciliation test suite |
| [Matplotlib](https://matplotlib.org/) (`3.10.0`) | PSF-based | Benchmark chart generation (`comparison_faults.png`, `comparison_latency.png`) |
| [SQLite](https://www.sqlite.org/) | Public Domain | Embedded transactional WAL ledger & audit-log storage |
| [React](https://react.dev/) (`18.3.1`) & [Vite](https://vite.dev/) (`6.0.5`) | MIT | QuorumPay interactive Cockpit UI |
| [Docker](https://www.docker.com/) & Node `20-alpine` | Apache-2.0 / MIT | Multi-stage image build, isolated services, and named volumes |

## Synthetic Data Disclosure

All account IDs (`cust-01`..`cust-20`, `cust-race`, `merch-01`..`merch-05`), `CLEARING` accounts, transactions, amounts (integer `paise`), and fault schedules are **100% synthetic fictional data** generated deterministically by [`scripts/seed.py`](scripts/seed.py), [`bench/workload.py`](bench/workload.py), and [`services/chaos/rules.py`](services/chaos/rules.py). No real user data, bank credentials, or external financial APIs were accessed.

## AI Assistance Disclosure

AI coding and planning assistants were used transparently as engineering collaborators during this project:
- **Architecture planning:** Claude (assisted in refining the blueprint, trade-offs, and invariants checklist).
- **Technical review & guidance:** Gemini (assisted with protocol review, edge-case checks, and phase scoping).
- **Implementation assistance:** AntiGravity IDE (assisted with scaffolding, code generation, test suites, Docker configuration, and documentation drafting).

All code, tests, real crash checks, benchmark outputs (`bench/results/*`), and claims were executed and verified directly inside this repository against live Docker containers.

## Hackathon Build Timeline (INVENTRA 2026 · Dec 23–24, 2026)

- **Phase 0:** Repository scaffold, Docker Compose topology, named volumes, health stubs, PID 1 supervisor.
- **Phase 1:** Shared `common/*` modules (WAL DB helper, canonical SHA-256 hashing, hash-chained audit log, Pydantic models), bank node schema/triggers/double-entry ledger, `scripts/seed.py`.
- **Phase 2:** Switch coordinator schema/triggers, idempotency fingerprinting, optimistic locking, transactional outbox dispatcher, deadline sweeper.
- **Phase 3:** Real `os._exit(137)` crash points, `force-abort`, Docker `tools` runner profile, independent read-only `scripts/verify_invariants.py` (`I1`–`I5` + hash chains).
- **Phase 4:** `chaos:8100` fault proxy (rules, seeded deterministic schedule, `/cockpit-api/*` pass-through), full inter-service routing, `S2`–`S4` live tests.
- **Phase 5:** Pure decision-table reconciler (`classify.py`), bank-first snapshots, chain anchors, 2-consecutive-scan escalation filter, atomic compensating reversals, `S6` split outcome.
- **Phase 6:** Fair non-strawman naive baseline (`MODE=naive|resilient`), `bench/*` runner, raw SQLite metric evaluator, committed `S1`–`S6` + 3-seed `MIXED` JSON/CSV/PNG results.
- **Phase 7:** React + Vite **QuorumPay** Cockpit (6 panels, live `I1`–`I5` banner, role filter, demo buttons, zero-CORS serving from `:8100`) and WSL2 `scripts/run_local.sh`.
- **Phase 8:** Multi-stage Docker build (no host Node.js required on fresh clone), `tests/test_p7_cockpit.py`, full Unstop documentation deliverables, and pre-submission hygiene audit.
