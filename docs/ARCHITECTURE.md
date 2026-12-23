# QuorumPay Architecture

## System Architecture Diagram

Each node runs as an independent process with its own isolated SQLite WAL database (`synchronous=FULL`, `busy_timeout=10000`, `foreign_keys=ON`). All inter-service traffic — including reconciliation snapshots and repair requests — passes through the `chaos:8100` HTTP proxy with `X-Source` headers so partitions and faults affect every participant honestly.

```mermaid
flowchart TB
  UI["Cockpit UI (React + Vite)<br/>served at :8100 / dev :3000"]
  LG["Benchmark / Load Client<br/>POST /payments + Idempotency-Key"]

  subgraph B1["Fault boundary: switch (supervisor :9001)"]
    S["switch :8001<br/>coordinator & outbox dispatcher"]
    SDB[("switch.db<br/>transactions, idempotency_keys,<br/>outbox, audit_log")]
    S --- SDB
  end

  subgraph B2["Fault boundary: issuer (supervisor :9002)"]
    I["issuer :8002<br/>customer bank"]
    IDB[("issuer.db<br/>accounts, ops,<br/>ledger_entries, audit_log")]
    I --- IDB
  end

  subgraph B3["Fault boundary: acquirer (supervisor :9003)"]
    A["acquirer :8003<br/>merchant bank"]
    ADB[("acquirer.db<br/>accounts, ops,<br/>ledger_entries, audit_log")]
    A --- ADB
  end

  subgraph B4["Fault boundary: reconciler"]
    R["reconciler :8004<br/>pure decision table & review queue"]
    RDB[("recon.db<br/>recon_runs, discrepancies,<br/>chain_anchors")]
    R --- RDB
  end

  X{{"chaos proxy :8100<br/>/to/{target}/{path} (faulted)<br/>/cockpit-api/{target}/{path} (non-faulted)"}}

  LG -->|HTTP POST + Idempotency-Key| S
  UI -->|relative paths, zero CORS| X
  S <-->|"X-Source: switch (2.0s timeout)"| X
  X <-->|prepare / commit / abort| I
  X <-->|prepare / commit / abort| A
  R <-->|"X-Source: reconciler<br/>snapshots & repairs"| X
```

*`reconciler` never opens or writes to another node's SQLite database directly. `issuer` and `acquirer` share one codebase (`services/bank/`) but run as separate containers with separate Docker named volumes (`issuer_data`, `acquirer_data`).*

---

## Transaction State Machine

```mermaid
stateDiagram-v2
  [*] --> INITIATED: POST /payments (tx: txn + idem + outbox + audit)
  INITIATED --> PENDING: dispatcher marks sent_any=1 before 1st send
  INITIATED --> FAILED: deadline expired while sent_any=0 (decision=ABORT)
  PENDING --> CONFIRMED: decision=COMMIT AND debit_ack=1 AND credit_ack=1
  PENDING --> FAILED: decision=ABORT AND debit_ack=1 AND credit_ack=1
  CONFIRMED --> REVERSED: compensating REVERSAL txn reaches CONFIRMED
  FAILED --> [*]
  REVERSED --> [*]

  note right of PENDING
    Overlay flag: review_status
    NONE | UNRESOLVED_MANUAL_REVIEW | ACKNOWLEDGED
    Does NOT add extra lifecycle states.
  end note
```

Four layers enforce legality:
1. Optimistic locking in code (`WHERE txn_id=? AND state=? AND version=?`).
2. Database trigger `trg_txns_legal_transition` blocking any edge outside the diagram above.
3. Database trigger `trg_txns_decision_write_once` making `decision` immutable once non-NULL.
4. Table `CHECK` constraints requiring `decision='COMMIT' AND debit_ack=1 AND credit_ack=1` for `CONFIRMED`/`REVERSED`, and `decision='ABORT' AND (sent_any=0 OR (debit_ack=1 AND credit_ack=1))` for `FAILED`.

---

## Component Responsibilities

| Service | Port / Control | Storage | Sole Responsibility |
|---|---|---|---|
| `switch` | `:8001` / `:9001` | `switch.db` (`switch_data`) | Accept payments idempotently, own lifecycle & write-once `decision`, dispatch durable outbox with jittered exponential backoff, sweep expired deadlines, orchestrate compensating reversals |
| `issuer` | `:8002` / `:9002` | `issuer.db` (`issuer_data`) | Own fictional customer accounts (`cust-01`..`cust-20`) & `CLEARING`, atomic conditional debit holds, abort tombstones, double-entry postings, hash-chained audit log |
| `acquirer` | `:8003` / `:9003` | `acquirer.db` (`acquirer_data`) | Own fictional merchant accounts (`merch-01`..`merch-05`) & `CLEARING`, credit prepare/commit/abort, double-entry postings, hash-chained audit log |
| `reconciler` | `:8004` | `recon.db` (`recon_data`) | Fetch bank-first snapshots via `chaos:8100`, verify `audit_chain` + `I1`–`I3` + `chain_anchors`, classify via pure `classify.py`, trigger safe idempotent repairs, manage 2-scan `UNRESOLVED_MANUAL_REVIEW` queue |
| `chaos` | `:8100` | In-memory rules/events | Carry all inter-service traffic, inject `partition`/`delay_response`/`drop_request`/`drop_response`/`duplicate` & seeded fault schedule, serve `/cockpit-api/*` pass-through, `/bench-results`, `/bench-charts/*`, and built Cockpit SPA |
| `supervisor` | PID 1 (`9001`–`9003`) | None | Launch single-worker `uvicorn` child, expose `GET /status`, `POST /kill` (`SIGKILL`), `POST /start`, `POST /restart` so chaos kills only the child while control ports stay alive |

---

## Protocol Sequence (Happy Path & Reconciliation)

```mermaid
sequenceDiagram
  participant C as Client
  participant S as switch
  participant X as chaos:8100
  participant I as issuer
  participant A as acquirer
  participant R as reconciler

  C->>S: POST /payments (Idempotency-Key)
  S->>S: write_tx(idempotency_keys + txn INITIATED + 2 prepare outbox + audit)
  S-->>C: 202 Accepted (settled: false)
  S->>S: mark PENDING (sent_any=1)
  S->>X: POST /to/issuer/internal/prepare (DEBIT)
  X->>I: atomic conditional hold (balance-held >= amt)
  I-->>S: PREPARED
  S->>X: POST /to/acquirer/internal/prepare (CREDIT)
  X->>A: validate ACTIVE merchant
  A-->>S: PREPARED
  S->>S: write_tx(decision=COMMIT + 2 commit outbox rows)
  S->>X: POST /to/issuer/internal/commit
  X->>I: double-entry (-amt customer, +amt CLEARING)
  I-->>S: 200 COMMITTED (debit_ack=1; still PENDING, settled: false)
  S->>X: POST /to/acquirer/internal/commit
  X->>A: double-entry (+amt merchant, -amt CLEARING)
  A-->>S: 200 COMMITTED (credit_ack=1 -> CONFIRMED, settled: true)

  Note over R,A: Reconciliation order: banks FIRST, switch LAST
  R->>X: GET /to/issuer/snapshot & /to/acquirer/snapshot
  R->>X: GET /to/switch/snapshot
  R->>R: verify chains + anchors + I1-I3, classify via pure decision table
  R->>X: safe repairs -> /to/switch/internal/apply-recon or /redrive/{txn_id}
```

---

## Reconciler Snapshot Consistency Model

The reconciler does **not** use a global cross-node snapshot lock or distributed transaction. Instead, it reads per-node read-committed snapshots in strict **bank-first order** (`issuer` and `acquirer` before `switch`). Because `switch` sends a `commit` only after its `decision='COMMIT'` row is durably committed, this order prevents falsely observing a valid commit without its corresponding decision. To avoid flagging normal in-flight payments during concurrent execution, non-terminal transactions younger than `grace_s=5.0` are skipped (except impossible contradictions), and any new escalation must appear in **2 consecutive identical scans** before transitioning to `UNRESOLVED_MANUAL_REVIEW`.

---

## CAP & Consistency Trade-offs

| Decision | Benefit | Cost Accepted |
|---|---|---|
| Consistency over availability for settlement | No money moves on a guess; zero false `CONFIRMED` | Under partition, payments stay `PENDING` or abort; prepared holds stay locked until healed |
| Single writer per account | Zero cross-node write conflicts or merge heuristics | An account cannot transact while its bank process is down |
| Durable coordinator instead of Raft/Paxos | Minimal, auditable, explainable protocol | `switch` is a single point of availability (not of durability across process crashes) |
| SQLite WAL + `synchronous=FULL` | Atomic local commit, zero external DB servers, inspectable `.db` files | One writer per node at a time; caps peak TPS |
| At-least-once delivery + receiver dedup | Effectively-once financial effects across retries/replays | Extra network messages per payment (more fault exposure in benchmarks) |
| Application-level HTTP proxy (`chaos:8100`) | Reproducible, seeded fault schedules & instant demo buttons | Simulates network faults; not a kernel packet-level partition |
