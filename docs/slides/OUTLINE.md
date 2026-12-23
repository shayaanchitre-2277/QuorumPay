# Slide Deck Outline — QuorumPay (8 Slides)

*Design principle: high-contrast dark-slate palette matching the Cockpit UI, large tabular numbers, max ~35 words per slide, visual diagrams & real charts first.*

---

### Slide 1 — Title & Claim
- **Visual:** Clean QuorumPay emblem + subtle 3-node icon row (`switch` — `issuer` — `acquirer`).
- **Headline:** **QuorumPay** — Fault-Tolerant Distributed Payment Reconciliation
- **Subtitle:** INVENTRA 2026 · PS-02 · *SIMULATION ONLY (fictional accounts & integer paise)*
- **Key Line:** "Zero duplicate effects and zero unexplained discrepancy after convergence, in our tested fault set."

### Slide 2 — The Real-World Failure Gap
- **Visual:** 4 crisp failure cards with icons:
  1. Retry storm → double debit
  2. 5s ack delay → false "settled" / "failed"
  3. Crash after commit → unknown outcome
  4. Partition / split → stranded or contradictory books
- **Callout:** Banks don't share one database transaction.

### Slide 3 — Architecture & Fault Boundaries
- **Visual:** Mermaid architecture diagram from [`../ARCHITECTURE.md`](../ARCHITECTURE.md) (`switch.db`, `issuer.db`, `acquirer.db`, `recon.db`, `chaos:8100` proxy).
- **3 micro-bullets:** 1 process = 1 SQLite WAL DB (`synchronous=FULL`) · All traffic + recon routed through `chaos:8100` · PID 1 supervisor enables real `SIGKILL` / `os._exit(137)`.

### Slide 4 — Core Correctness Mechanisms
- **Visual:** Compact state-machine diagram (`INITIATED → PENDING → CONFIRMED / FAILED → REVERSED`) + 4 defense icons.
- **Pillars:** Idempotency key + SHA-256 fingerprint · Transactional outbox + abort tombstones · Double-entry `CLEARING` (`UNIQUE(txn_id, account_id)`) · Write-once `decision` + DB triggers & dual-ack `CHECK`.

### Slide 5 — Independent Reconciliation & Honest Escalation
- **Visual:** 3-step horizontal flow: **Bank-first Snapshots** (`issuer`, `acquirer`, then `switch`) → **Pure Decision Table** (`classify.py` + `I1`–`I3` + SHA-256 anchors) → **2-Scan Filter** (auto-repair vs. `UNRESOLVED_MANUAL_REVIEW`).
- **Callout:** `S6` split outcome flags `₹250.00` evidence — moves zero money automatically.

### Slide 6 — Live Demo Cue
- **Visual:** Single clean screenshot/frame of the QuorumPay Cockpit (`http://localhost:8100/`).
- **Checklist cues:** Load (25 txns) → Delay 5s → Replay 5x → Partition 25s → Crash `issuer` (`exit 137`) & Recover → Split Outcome (`S6`) Review Queue.

### Slide 7 — Fair Benchmark Results (Real Data)
- **Visual:** Embed [`../../bench/results/comparison_faults.png`](../../bench/results/comparison_faults.png) (left) and [`../../bench/results/comparison_latency.png`](../../bench/results/comparison_latency.png) (right).
- **Framing note:** *"Naive is intentionally a strong, non-strawman baseline (retaining SQLite WAL, `synchronous=FULL`, and atomic conditional debit checks); the measured delta isolates the exact marginal value of idempotency, transactional outbox, 2PC holds, and deterministic reconciliation."*
- **Bottom strip (MIXED 3-seed median):**
  - Dup Debits: `13.0 → 0.0` · Dup Credits: `7.0 → 0.0` · Balance Disc: `₹1,230.00 → ₹0.00` · Stranded: `20.0 → 0.0` · Avail (≤3s): `96.67% → 100.0%`
  - **Honest trade-off:** TPS `2.19 → 1.13` · Settle p50 `892ms → 20.7s` (durable 2PC + waiting under partition).

### Slide 8 — Honest Limitations, Production Path & Q&A
- **Left (Limitations):** Single `switch` availability point · Process crashes only (no disk/power-loss test) · Honest-node assumption · SQLite single-writer cap · App-layer chaos proxy.
- **Right (Production Path):** Replicated PostgreSQL per bank · Raft-replicated coordinator · mTLS & signed messages · Durable broker · External hash anchoring & EOD settlement files.
- **Footer:** Repo link · Backup video link · `docker compose up -d --build`
