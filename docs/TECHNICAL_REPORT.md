# Technical Report — QuorumPay (INVENTRA 2026 · PS-02)

**Fault-Tolerant Distributed Digital Payment Reconciliation System**  
*All data, accounts, and balances are fictional (`SIMULATION ONLY`). All metrics cite committed outputs in [`../bench/results/`](../bench/results/).*

---

## 1. Problem Statement & Real-World Failure Modes

Modern instant payment flows span separate institutions that cannot share a single database transaction. Failures occur precisely across the network and process boundaries between coordinator, issuing bank, and acquiring bank:

1. **Duplicate client retries & replays:** A mobile app or merchant retries after a timeout, risking double debits or double credits.
2. **Delayed acknowledgements:** A bank commits funds, but its HTTP response arrives after the caller's timeout — causing premature "failed" or "settled" UI states.
3. **Crash after commit, before reply:** A bank commits a debit durably and crashes before returning `200 OK`, leaving the coordinator uncertain whether money moved.
4. **Network partitions:** A link between coordinator and merchant bank drops mid-flight, tempting naive systems to guess or leave half-settled transfers stranded.
5. **Contradictory / split outcomes:** External intervention or protocol violation produces one committed leg and one aborted leg — a case where blind auto-repair would silently fabricate or destroy money.

QuorumPay solves this with **zero duplicate effects and zero unexplained discrepancy after convergence, in our tested fault set**. Invariants `I1`–`I5` are verified by automated tests and independent runtime checks (not a formal mathematical proof).

---

## 2. Target Users & Roles

- **Customers (`cust-01`..`cust-20`):** Expect no double charges, honest `Pending` vs. `Settled` status during delays, and guaranteed release of holds when a payment aborts.
- **Merchants (`merch-01`..`merch-05`):** Expect reliable settlement confirmation without phantom credits or duplicate payouts when messages replay.
- **Payment Operations Engineers (Operators):** Need cross-ledger visibility (`CLEARING` diff), tamper-evident audit chains, one-click fault reproduction, automated safe recovery for parked messages, and a human review queue for irreconcilable contradictions.

---

## 3. System Constraints & Non-Goals

**Constraints:**
- Three independent transaction nodes (`switch`, `issuer`, `acquirer`) with zero shared databases; one SQLite WAL file per process (`synchronous=FULL`, `busy_timeout=10000`, `foreign_keys=ON`).
- All money represented as integer `paise`; all transaction IDs as text UUIDs; all timestamps as UTC ISO-8601.
- All inter-service communication (including reconciliation) routed through `chaos:8100` with `X-Source` headers.
- Database files stored inside Docker named volumes (never `/mnt/c`) to guarantee reliable POSIX WAL locking.

**Explicit Non-Goals (Out of Scope):**
- Multi-node consensus (Raft/Paxos) or replicated switch availability
- Multi-currency FX, fees, partial refunds, or fraud scoring
- Disk-loss / power-loss recovery or backups across machines
- Production inter-bank authentication, mTLS, or real payment rails (UPI/IMPS/NPCI)

---

## 4. System Design & Key Architectural Decisions

### 4.1 Simplified Two-Phase Commit Saga with Durable Coordinator
QuorumPay models payments as a three-node saga coordinated by `switch`:
- **Phase 1 (`prepare`):** `switch` writes `idempotency_keys`, `transactions` (`state='INITIATED'`, `deadline_at = now + 10s`), both `prepare` outbox rows (debit first, credit second), and an audit row in one `write_tx`. `issuer` places an atomic conditional debit hold (`UPDATE accounts SET held_paise = held_paise + :amt, version = version + 1 WHERE account_id = :id AND status = 'ACTIVE' AND balance_paise - held_paise >= :amt`). `acquirer` validates the merchant account is `ACTIVE`.
- **Decision:** Both `PREPARED` → write-once `decision='COMMIT'` + enqueue both `commit` rows atomically. Any `REJECTED`/`ABORTED` or 10s deadline expiry while undecided → write-once `decision='ABORT'`, cancel unsent prepares, enqueue both `abort` rows.
- **Phase 2 (`commit` / `abort` + dual acks):** Only when **both** banks acknowledge (`debit_ack=1 AND credit_ack=1`) does `switch` transition `PENDING -> CONFIRMED` (or `FAILED`). `settled: true` is returned **exclusively** for `state == 'CONFIRMED'`.

### 4.2 Idempotency, Tombstones & Guarded State Machine
- **Client idempotency:** `(client_id, Idempotency-Key)` + SHA-256 canonical JSON request fingerprint covering `(kind, debit_node, debit_account, credit_node, credit_account, amount_paise)`. Same key + same hash replays the existing `txn_id`; same key + different hash returns HTTP `422`.
- **Node-level deduplication:** Bank `ops` table stores one row per `txn_id`. Replaying `prepare` returns the stored vote even if funds changed; mismatched payload returns HTTP `409`.
- **Abort-before-prepare tombstones:** If `abort` arrives before `prepare`, the bank inserts an `ABORTED` tombstone (`account_id='__TOMBSTONE__'`, `request_hash=''`) so a late `prepare` can never create a hold.
- **Database-enforced guards:** `trg_txns_legal_transition`, write-once `trg_txns_decision_write_once`, dual-ack `CHECK` constraints, `UNIQUE(txn_id, account_id)` on `ledger_entries`, and append-only `UPDATE`/`DELETE` triggers on `ledger_entries` and `audit_log`.
- **Transactional outbox:** Single background dispatcher polls `outbox` with jittered exponential backoff (`0.3s, 0.7s, 1.5s, 3.0s, 6.0s`) and parks rows after 5 attempts for reconciliation.

### 4.3 Double-Entry `CLEARING` Accounting & Tamper-Evident Audit Chains
Every commit atomically inserts both the customer/merchant entry and its offsetting `CLEARING` contra-entry inside one `write_tx`, ensuring ledger entries per bank always sum to `0` (`I1`). Every state change appends `hash = SHA256(prev_hash + canonical_json(ts, txn_id, event, detail))` with genesis `prev_hash = "0"*64`, anchored in `recon.db` (`chain_anchors`) to detect rollback or rebuilds.

### 4.4 Bank-First Reconciliation & 2-Consecutive-Scan Filter
`reconciler` fetches snapshots strictly via `chaos:8100` in order **`issuer` → `acquirer` → `switch`**. Because a `commit` is sent only after `decision='COMMIT'` is durable on `switch`, this read order prevents falsely observing a valid commit without its decision. A pure decision-table function (`services/reconciler/classify.py`) classifies every row into safe auto-repairs (`RECORD_ACKS_CONFIRM`, `REDRIVE_COMMIT`, `REDRIVE_ABORT`, `DECIDE_ABORT`) or escalations (`ESCALATE_REVIEW`). First-seen escalations require a second confirmation scan (~250ms) before becoming `UNRESOLVED_MANUAL_REVIEW`, filtering transient snapshot timing noise. Contradictions (`S6`) never move money automatically.

### 4.5 Compensating Reversals
`POST /payments/{txn_id}/reverse` creates a new `kind='REVERSAL'` transaction with swapped roles (debit merchant, credit customer), protected against duplicate live reversals by partial unique index `one_live_reversal`. When the reversal reaches `CONFIRMED`, the original payment transitions `CONFIRMED -> REVERSED` in the **exact same `write_tx`**.

---

## 5. Synthetic Data & Reproducible Fault Provenance

- **Seeded accounts (`scripts/seed.py`):** Deterministic fictional `cust-01`..`cust-20` + `CLEARING` on `issuer`, and `merch-01`..`merch-05` + `CLEARING` on `acquirer`. Zero real customer or bank data is used.
- **Workloads (`bench/workload.py`):** Seeded PRNG (`random.Random(seed)`) generates deterministic payment sequences and replay selections with unique `client_ref` tracking in both modes.
- **Chaos schedule (`services/chaos/rules.py`):** Deterministic per-request hash `SHA256(f"{seed}:{client_ref}:{leg}:{phase}:{attempt}")` ensures `naive` and `resilient` face a reproducible fault schedule.

---

## 6. Validation & Benchmark Results Summary

- **Automated tests:** Full `pytest` suite (`tests/test_p1_bank.py` through `tests/test_p7_cockpit.py`) covers SQLite pragmas, audit tampering, 100 concurrent ₹100 holds against ₹1,000 (`10 PREPARED / 90 REJECTED`), illegal state transitions, 50 concurrent same-key requests, real `os._exit(137)` crashes on both `issuer` and `switch`, `S2`–`S6`, pure decision-table coverage, atomic reversals, naive baseline mechanics, and image-baked Cockpit serving.
- **Independent invariant verifier:** `scripts/verify_invariants.py` opens all three SQLite DB files directly with `file:...?mode=ro` + `PRAGMA query_only=ON` to verify `I1`–`I5` and SHA-256 hash chains without trusting service APIs.
- **Committed benchmark outputs:** [`../bench/results/benchmark_summary.csv`](../bench/results/benchmark_summary.csv) and [`../bench/results/benchmark_raw.json`](../bench/results/benchmark_raw.json) (`2026-12-23T17:21:42.674203Z`).
  - **S1 (600 txns incl. 100×₹100 race):** Both modes hit `10/10` contention with `0` duplicates; naive raw TPS `42.22` vs. resilient `23.76`; resilient accept p50 `80.66ms` vs. naive `833.43ms`.
  - **S2 (50× same-key + 5× dup):** Naive produced `249` dup debits, `249` dup credits, `₹49,800.00` discrepancy; resilient produced `0` dupes, `₹0.00` discrepancy.
  - **S3 (5s delay, 2s timeout):** Naive double-credited (`dup_c=1`, `₹120.00` imbalance); resilient stayed `PENDING` and converged with `0` dupes, `₹0.00` imbalance.
  - **S4 (30s partition):** Naive stranded `10/10` (`₹268.00` imbalance); resilient aborted & reconciled (`recon_rate=1.0`, `conv=570.92ms`) to `₹0.00` imbalance.
  - **S5 (real `issuer` crash):** Naive double-debited (`dup_d=1`, `₹150.00` imbalance); resilient recovered (`health=732.82ms`, `backlog=1304.63ms`) with `0` dupes.
  - **S6 (split outcome):** Resilient escalated `correct_escalations=1` (`UNRESOLVED_MANUAL_REVIEW`), moved zero money, and preserved the exact `₹250.00` (`25000` paise) imbalance honestly.
  - **MIXED (3-seed median):** Resilient cut duplicate debits (`13.0 → 0.0`), duplicate credits (`7.0 → 0.0`), balance discrepancy (`₹1,230.00 → ₹0.00`), cross-ledger imbalance (`₹752.00 → ₹0.00`), and stranded payments (`20.0 → 0.0`), with `100.0%` availability vs. `96.67%` — at the cost of lower median TPS (`1.13` vs. `2.19`) and higher settle latency (`20709.81ms` vs. `892.36ms`).

See [`EVALUATION.md`](EVALUATION.md) for full tables and charts.

---

## 7. Honest Limitations & Known Failure Cases

1. **`switch` is a single point of availability:** While `switch` is down, no new payments are accepted and prepared holds remain locked until it restarts and resumes from `switch.db`.
2. **Process-crash durability only:** Tested against real `os._exit(137)` and `SIGKILL`. Physical disk failure, restoring stale snapshots, or power-loss fsync anomalies were not tested.
3. **No bank replicas:** An account is unavailable while its bank process is stopped.
4. **Honest-node assumption:** SHA-256 hash chains and `chain_anchors` detect casual tampering and rollbacks, but cannot defend against a malicious operator controlling all files.
5. **SQLite single-writer bottleneck:** Serializing writes via `BEGIN IMMEDIATE` caps peak TPS per bank node.
6. **Application-layer chaos proxy:** Faults simulate HTTP/network failure on one host; they do not model BGP flips, asymmetric TCP half-opens, or clock skew.
7. **S6 intentionally leaves an imbalance:** By design, contradictory bank evidence is escalated without auto-adjustment (`₹250.00` imbalance remains flagged until resolved externally).

---

## 8. Production Deployment Path

1. Replace SQLite with **replicated PostgreSQL** (`synchronous_commit=remote_apply`) per institution with encrypted backups and point-in-time recovery.
2. Replace the single `switch` process with a **replicated/partitioned coordinator** (e.g., Raft-backed state log) so coordinator loss does not stall prepared holds.
3. Enforce **mTLS, signed inter-bank messages, and strict RBAC** (removing all unauthenticated `/_admin/*` and `/_chaos/*` endpoints).
4. Introduce a **durable message broker** (e.g., Kafka / RabbitMQ with outbox CDC) for horizontal dispatch throughput.
5. Periodically anchor audit-chain head hashes to an **external immutable store** and reconcile continuously against **end-of-day settlement files** (e.g., ISO 20022 / clearing-house reports).
