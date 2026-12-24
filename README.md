# QuorumPay
https://drive.google.com/file/d/1MWBVZkosOxmowyoiZn2mdL1MuCDi_ucU/view?usp=sharing 
- **Presentation Deck (PDF):** [View Slides](docs/slides/QuorumPay-INVENTRA-2026.pdf) 
**Fault-Tolerant Distributed Digital Payment Reconciliation System · INVENTRA 2026 (PS-02)**

QuorumPay is a three-node payment saga (coordinator `switch`, `issuer` bank, and `acquirer` bank) plus an independent `reconciler` and application-level `chaos` fault proxy, demonstrating **zero duplicate effects and zero unexplained discrepancy after convergence, in our tested fault set**. Invariants `I1`–`I5` are verified by automated tests and runtime checks (not a formal mathematical proof).

> **Simulation & Boundaries Notice**
> - All accounts (`cust-01`..`cust-20`, `merch-01`..`merch-05`), transactions, and integer `paise` balances are **fictional simulation data** (`SIMULATION ONLY`).
> - Fault injection runs at the **application layer** through the `chaos:8100` HTTP proxy on a single machine (not kernel packet drops or multi-host networking).
> - Admin, chaos, and supervisor control endpoints (`:9001`–`:9003`, `/_admin/*`, `/_chaos/*`) are **unauthenticated and bound to localhost** for demo/testing only.

---

## Docker Quickstart

No host Node.js or Python installation is required — the React + Vite Cockpit is built inside the Docker image via a multi-stage `node:20-alpine` → `python:3.11-slim` `Dockerfile`.

```bash
git clone https://github.com/shayaanchitre-2277/QuorumPay.git && cd QuorumPay
docker compose up -d --build
# Open http://localhost:8100/ in your browser
```

*Wait ~5s after `docker compose up -d --build` (or watch the Cockpit **NodesPanel** turn green) before sending payments.*

**No-Docker WSL2 / Linux fallback:**

```bash
bash scripts/run_local.sh
# Stores SQLite WAL databases in .local_data/ (avoid /mnt/c for reliable WAL locking)
# Open http://localhost:8100/
```

---

## Reproducing Tests, Invariants & Benchmarks

```bash
# 1. Full automated test suite (Phases 1–7, including real os._exit(137) crashes & live chaos)
docker compose run --rm tools python -m pytest -v

# 2. Independent read-only invariant checker (I1–I5 + SHA-256 hash chains)
docker compose run --rm tools python scripts/verify_invariants.py

# 3. Fair Naive vs. Resilient benchmark (S1–S6 + MIXED across seeds 1, 2, 3)
docker compose run --rm tools python -m bench.run --modes naive,resilient --seeds 1,2,3
```

---

## Headline Results — MIXED Scenario (3-Seed Median, Seeds `1, 2, 3`)

Source: [`bench/results/benchmark_summary.csv`](bench/results/benchmark_summary.csv) and [`bench/results/benchmark_raw.json`](bench/results/benchmark_raw.json) (generated `2026-12-23T17:21:42.674203Z`). Both modes share identical SQLite WAL pragmas (`synchronous=FULL`, `busy_timeout=10000`), atomic debit balance checks, `2.0s` timeouts, and the same seeded chaos schedule (`10%` client replays, `5%` `drop_request`, `5%` `drop_response`, `5%` `delay_response` `3000ms`, 1 real `issuer` crash, 1 temporary `15s` `switch <-> acquirer` partition).

| Metric | Naive Baseline (median [min–max]) | QuorumPay Resilient (median [min–max]) |
|---|---|---|
| Duplicate debits | `13.0` [`10.0`–`14.0`] | **`0.0`** [`0.0`–`0.0`] |
| Duplicate credits | `7.0` [`5.0`–`9.0`] | **`0.0`** [`0.0`–`0.0`] |
| Balance discrepancy | `₹1,230.00` [`₹977.00`–`₹1,414.00`] | **`₹0.00`** [`₹0.00`–`₹0.00`] |
| Cross-ledger imbalance | `₹752.00` [`₹657.00`–`₹824.00`] | **`₹0.00`** [`₹0.00`–`₹0.00`] |
| Lost accepted records | `0.0` [`0.0`–`0.0`] | **`0.0`** [`0.0`–`0.0`] |
| Stranded accepted | `20.0` [`20.0`–`20.0`] | **`0.0`** [`0.0`–`0.0`] |
| Availability (≤ 3s response) | `96.67%` [`95.0%`–`98.33%`] | **`100.0%`** [`100.0%`–`100.0%`] |
| Accept p50 / p95 (ms) | `964.12` / `2428.66` | **`40.81` / `71.03`** *(resilient vs. naive: `40.81ms vs 964.12ms`)* |
| Settle p50 / p95 (ms) | `892.36` / `2359.63` | `20709.81` / `49191.39` *(cost of holding under partition)* |
| Throughput TPS (terminal / confirmed) | `2.19` / `1.46` | `1.13` / `0.66` *(cost of durable 2PC + outbox)* |

Full S1–S6 and per-seed tables plus honest limitations live in [`docs/EVALUATION.md`](docs/EVALUATION.md).

---

## 5-Minute Judge Walkthrough (`http://localhost:8100/`)

1. **Seed Fresh Data** — resets all nodes to `resilient` mode with 20 customers, 5 merchants, and `CLEARING` accounts.
2. **Run Concurrent Load (25 txns)** — watch `202` acceptances settle to `CONFIRMED` with live `I1`–`I5` & audit chains green.
3. **Delay Ack 5s + Send Payment** — triggers `2.0s` switch timeout; shows `PENDING` / `settled: false` until idempotent retry confirms.
4. **Replay Last Payment (5x)** — resends identical `Idempotency-Key` 5x → 1 `txn_id`, 1 debit pair, 1 credit pair.
5. **Partition Merchant Bank (25s)** → wait past 10s deadline → **Heal All Faults** — refuses to falsely confirm; aborts and converges cleanly.
6. **Arm Crash-After-Debit & Send** → `issuer` dies via `os._exit(137)` after durable debit commit → **Restart Issuer** → **Run Reconciliation** — recovers with zero duplicates.
7. **Trigger Split Outcome (S6)** — forces an impossible contradiction (`issuer` aborted, `acquirer` committed) → opens **Review Queue** with full JSON evidence and zero automatic money movement.

---

## Deliverables Index

- [`docs/TECHNICAL_REPORT.md`](docs/TECHNICAL_REPORT.md) — full engineering design, trade-offs, provenance, results & production path
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Mermaid system architecture, state machine & component contracts
- [`docs/EVALUATION.md`](docs/EVALUATION.md) — metric formulas, full S1–S6 + MIXED tables, charts & honest failures
- [`docs/DEMO_PLAN.md`](docs/DEMO_PLAN.md) — timestamped 5-minute demo script, top 5 judge Q&A & backup checklist
- [`docs/slides/OUTLINE.md`](docs/slides/OUTLINE.md) — 8-slide visually driven presentation outline
- [`docs/UNSTOP_ABSTRACT.md`](docs/UNSTOP_ABSTRACT.md) — ready-to-paste Unstop project abstract
- [`ATTRIBUTION.md`](ATTRIBUTION.md) — third-party libraries, synthetic data, AI disclosures & build timeline
