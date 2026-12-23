# 5-Minute Live Demo Plan — QuorumPay

Start with Docker Desktop running, `docker compose up -d --build` healthy, and **`http://localhost:8100/`** open in a browser (full-screen, 100–110% zoom). Pre-load **Seed Fresh Data** once before the timer starts so the screen is clean and all `I1`–`I5` pills are green.

---

## Timestamped Script (0:00 – 5:00)

| Time | Cockpit Action / Button | What to Point At | Key Line to Say |
|---|---|---|---|
| **0:00** | Show **NodesPanel** top bar | 4 cards (`switch.db`, `issuer.db`, `acquirer.db`, `recon.db`), `SIMULATION ONLY` pill, green `I1`–`I5` banner | "Three independent nodes, three separate SQLite WAL databases, fictional paise only. `issuer` and `acquirer` share code but run as isolated processes with separate volumes." |
| **0:30** | Click **Run Concurrent Load (25 txns)** | Transactions tab (`CONFIRMED` / `SETTLED` pills) + **Raw Ledgers & Diff** (`Net Imbalance = ₹0.00`) | "25 concurrent payments accepted with `202` in tens of milliseconds. `SETTLED` turns green only after both banks durably acknowledge." |
| **1:00** | Click **Delay Ack 5s + Send Payment** | Transactions tab shows `PENDING` with `decision: COMMIT`, `settled: PENDING`, then flips to `CONFIRMED` | "Even with a durable `COMMIT` decision, a 5s response delay hits our 2s timeout — so we honestly report `PENDING` until the idempotent retry is acknowledged." |
| **1:30** | Click **Replay Last Payment (5x)** | Toast says `1 unique txn_id`; switch to **Raw Ledgers & Diff** (only 1 debit pair + 1 credit pair) | "Five simultaneous retries with the same `Idempotency-Key` map to one transaction ID and one double-entry posting on each bank." |
| **2:00** | Click **Partition (25s)** | **NodesPanel** shows `PARTITIONED`; 3 payments stay `PENDING` (never `CONFIRMED`), then abort after 10s deadline | "When `switch ↔ acquirer` is cut, we refuse to guess. Payments never falsely settle; after the 10s deadline they abort and wait cleanly for acks." |
| **2:35** | Click **Heal All Faults** → **Arm Crash & Send** | `issuer` card flips to **`CRASHED`** with `Last exit: 137`; supervisor stays `ONLINE` | "Optional CLI proof: `docker compose kill -s SIGKILL issuer`. Here `os._exit(137)` killed `issuer` right after SQLite committed the debit, before replying." |
| **3:05** | Click **Restart Issuer** → **Run Reconciliation** | `issuer` gets a new PID; payment finishes `CONFIRMED` with 1 debit pair; `I1`–`I5` banner stays green | "Outbox retry hits `issuer` idempotently (`already_committed: true`), and bank-first reconciliation clears any parked rows." |
| **3:45** | Click **Trigger Split Outcome (S6)** → open **Review Queue** tab | Unresolved badge `1`, `SPLIT_OUTCOME` card, expand JSON evidence, point at `"no money moved automatically"` | "If `issuer` force-aborts after `acquirer` commits, records contradict the protocol. Instead of guessing, we preserve both records, flag `UNRESOLVED_MANUAL_REVIEW`, and let an operator acknowledge with a note." |
| **4:25** | Open **Benchmarks** tab | Real `comparison_faults.png`, `comparison_latency.png`, and `MIXED_MEDIAN` table | "Against a fair naive baseline sharing identical SQLite pragmas and atomic balance checks, QuorumPay cut median MIXED faults from `13.0` dup debits / `7.0` dup credits / `₹1,230.00` discrepancy / `20.0` stranded down to `0.0` — honestly trading throughput (`1.13` vs `2.19` TPS) for safety." |

*Optional live terminal proof (if a judge asks):*
```bash
docker compose kill -s SIGKILL issuer
docker compose run --rm tools python scripts/verify_invariants.py
```

---

## Top 5 Judge Q&A Defenses

1. **"Isn't this just two-phase commit? What if `switch` dies?"**  
   Yes — a simplified 2PC saga with a durable coordinator. If `switch` dies, banks keep prepared holds locked and wait. On restart, `switch` resumes from `switch.db`: durable `COMMIT`/`ABORT` decisions are redelivered and expired undecided transactions are aborted. We accept blocking to avoid conflicting outcomes.
2. **"Why didn't you use Raft or Paxos?"**  
   Consensus keeps replicas of *one* log available. Our problem is atomic settlement across *two* independent owners of different accounts. Raft could later replicate the `switch` to remove its availability bottleneck, but it would not replace prepare/commit across banks.
3. **"Do you guarantee exactly-once delivery?"**  
   No — delivery is **at-least-once**. Financial effects are applied once (`effectively-once`) because each bank records `ops` and `ledger_entries` atomically in a single `write_tx` guarded by `UNIQUE(txn_id, account_id)` and abort tombstones.
4. **"How do you know balances are actually right?"**  
   Every commit writes a balanced double-entry `CLEARING` pair, and independent code (`scripts/verify_invariants.py`) opens all three SQLite files read-only (`PRAGMA query_only=ON`) to check `I1`–`I5` and SHA-256 hash chains without trusting service APIs. That is strong test/runtime evidence, not a formal proof.
5. **"Why didn't you auto-resolve S6?"**  
   One bank says money moved and the other says it did not, violating protocol rules. Any automatic fix guesses which ledger lied. A human needs external settlement evidence, so we escalate with full JSON evidence and move zero money.

---

## Backup Video Recording Checklist

- [ ] Docker Desktop healthy; run `docker compose up -d --build` cleanly before recording.
- [ ] Verify `http://localhost:8100/` loads with zero browser DevTools console/CORS errors.
- [ ] Keep screen resolution `1920×1080`, hide unrelated notifications/tabs, zoom browser to `100%`–`110%`.
- [ ] Record the full 5-minute script continuously (no cuts during Crash/Restart or S6).
- [ ] Save backup MP4 locally + upload unlisted link and verify it plays while logged out before 17:00 IST.
- [ ] Keep terminal ready showing `docker compose run --rm tools python -m pytest -v` summary and `verify_invariants.py` JSON output.
