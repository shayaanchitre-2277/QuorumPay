PS-02 Master Blueprint: Payment Reconciliation System
INVENTRA 2026 · Prepared 23 December 2026 · Deadline 24 December, 6:00 PM IST · Status: awaiting your approval
Approve these before Phase 1
1.	Model: a three-node payment saga (switch, issuer bank, acquirer bank), a simplified two-phase commit with a durable coordinator. It is not Raft or a replicated ledger.
2.	Storage: SQLite in WAL mode, one database file per process.
3.	Claim wording: say “zero duplicate effects and zero unexplained discrepancy after convergence, in our tested fault set”. The deliberately ambiguous scenario leaves a real imbalance that is flagged, so a blanket “0.00” would be false.
4.	UI: React with Vite instead of Next.js. Nothing here needs server rendering.
5.	Proof wording: we check invariants by test and at runtime. This is not a formal proof.
1. System Architecture and Winning Strategy
Node topology
Service	Sole responsibility	Database	API / control port
switch	Accept payments, own the lifecycle and the commit/abort decision, deliver messages	switch.db	8001 / 9001
issuer	Own customer accounts, holds and ledger	issuer.db	8002 / 9002
acquirer	Own merchant accounts and ledger	acquirer.db	8003 / 9003
reconciler	Compare the three records, request safe repairs, keep the review queue	recon.db	8004
chaos	Carry all inter-service traffic, inject faults, serve the built UI	none (rules in memory)	8100
cockpit	Operator, customer and merchant views (dev server only)	none	3000
The first three are the required transaction nodes. issuer and acquirer share one codebase but run as separate processes with separate data. Say that openly.
Communication and fault layer
•	HTTP and JSON. Every inter-service call goes to http://chaos:8100/to/{target}/{path} with an X-Source header. The reconciler uses the same route, so a partition affects it too.
•	The switch writes each outgoing message to its outbox in the same local transaction as the state change. A dispatcher sends it and retries.
•	Delivery is at-least-once. Receivers deduplicate, giving effectively-once financial effects. Never say “exactly-once delivery”.
•	Chaos rules match on source, target and verb, and expire by count or time. Benchmark faults come from a seeded hash, so both engines face a reproducible schedule.
•	Each node runs under a small supervisor whose control port can kill and restart the node process. This works the same in Docker and locally.
Architecture diagram
flowchart TB
  C[Load generator / Cockpit] -->|POST payments + Idempotency-Key| S
  subgraph F1[Fault boundary: switch process]
    S[switch :8001] --- SDB[(switch.db<br/>txns, idempotency, outbox, audit)]
  end
  subgraph F2[Fault boundary: issuer process]
    I[issuer :8002] --- IDB[(issuer.db<br/>accounts, ops, ledger, audit)]
  end
  subgraph F3[Fault boundary: acquirer process]
    A[acquirer :8003] --- ADB[(acquirer.db<br/>accounts, ops, ledger, audit)]
  end
  subgraph F4[Fault boundary: reconciler process]
    R[reconciler :8004] --- RDB[(recon.db<br/>runs, discrepancies, chain anchors)]
  end
  X{{chaos proxy :8100<br/>partition, delay, drop, duplicate}}
  S <--> X
  X <--> I
  X <--> A
  R <-->|snapshots and redrive requests| X
The reconciler never writes to another node’s database.
Key trade-offs
Choice	What we gain	What we pay
Consistency over availability for settlement	No money moves on a guess	Under partition, payments stay PENDING or fail; held funds may stay locked
Single writer per account	No cross-node write conflicts, no merge rules	An account is unavailable while its bank node is down
Coordinator instead of consensus	Small, explainable, buildable in 22 hours	The switch is a single point of availability (not of durability across process crashes)
SQLite WAL, synchronous=FULL	No database server, atomic commit, simple crash recovery, one file to inspect	One writer at a time per node; no row locks; no replication
Application-level proxy	Deterministic, scriptable faults	It simulates the network; it is not a real packet partition
Why SQLite over PostgreSQL: three Postgres instances add startup ordering, credentials and pool failures without improving the protocol you are being judged on. Keep database files in Docker named volumes or the WSL filesystem, never under /mnt/c, where file locking and speed are unreliable.
Out of scope: consensus, switch replication, sharding, real authentication and TLS between nodes, multi-currency, fees, partial refunds, fraud checks, disk-loss recovery, real payment rails.
How this wins
Show evidence a judge can inspect: raw ledgers from three databases, a real process kill, a seeded baseline comparison, an invariant checker, and one case the system honestly refuses to auto-resolve.
2. Detailed Technical Specification
All money is integer paise. All IDs are text UUIDs. All times are UTC. Every connection sets journal_mode=WAL, synchronous=FULL, busy_timeout=5000, foreign_keys=ON.
Switch schema
CREATE TABLE transactions(
  txn_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('PAYMENT','REVERSAL')),
  original_txn_id TEXT REFERENCES transactions(txn_id),
  client_id TEXT NOT NULL, client_ref TEXT,
  debit_node TEXT NOT NULL, debit_account TEXT NOT NULL,
  credit_node TEXT NOT NULL, credit_account TEXT NOT NULL,
  amount_paise INTEGER NOT NULL CHECK(amount_paise>0),
  state TEXT NOT NULL CHECK(state IN ('INITIATED','PENDING','CONFIRMED','FAILED','REVERSED')),
  decision TEXT CHECK(decision IN ('COMMIT','ABORT')),
  debit_vote TEXT, credit_vote TEXT,
  debit_ack INTEGER NOT NULL DEFAULT 0,
  credit_ack INTEGER NOT NULL DEFAULT 0,
  review_status TEXT NOT NULL DEFAULT 'NONE'
    CHECK(review_status IN ('NONE','UNRESOLVED_MANUAL_REVIEW','ACKNOWLEDGED')),
  fail_reason TEXT, version INTEGER NOT NULL DEFAULT 0,
  deadline_at TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  CHECK(state NOT IN ('CONFIRMED','REVERSED')
        OR (decision IS 'COMMIT' AND debit_ack=1 AND credit_ack=1)),
  CHECK(state<>'FAILED' OR (decision IS 'ABORT' AND debit_ack=1 AND credit_ack=1))
);
CREATE UNIQUE INDEX one_live_reversal ON transactions(original_txn_id)
  WHERE kind='REVERSAL' AND state<>'FAILED';

CREATE TABLE idempotency_keys(
  client_id TEXT, idem_key TEXT, request_hash TEXT NOT NULL,
  txn_id TEXT NOT NULL REFERENCES transactions(txn_id), created_at TEXT NOT NULL,
  PRIMARY KEY(client_id, idem_key));

CREATE TABLE outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT NOT NULL REFERENCES transactions(txn_id),
  target TEXT NOT NULL, verb TEXT NOT NULL CHECK(verb IN ('prepare','commit','abort')),
  payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PENDING','DONE','PARKED','CANCELLED')),
  last_error TEXT, UNIQUE(txn_id,target,verb));
Bank node schema (issuer and acquirer)
CREATE TABLE accounts(
  account_id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK(type IN ('CUSTOMER','MERCHANT','CLEARING')),
  opening_paise INTEGER NOT NULL, balance_paise INTEGER NOT NULL,
  held_paise INTEGER NOT NULL DEFAULT 0 CHECK(held_paise>=0),
  status TEXT NOT NULL DEFAULT 'ACTIVE', version INTEGER NOT NULL DEFAULT 0,
  CHECK(type='CLEARING' OR balance_paise-held_paise>=0));

CREATE TABLE ops(          -- node-level idempotency table
  txn_id TEXT PRIMARY KEY, side TEXT NOT NULL CHECK(side IN ('DEBIT','CREDIT')),
  account_id TEXT NOT NULL, amount_paise INTEGER NOT NULL, request_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PREPARED','REJECTED','COMMITTED','ABORTED')),
  reason TEXT, updated_at TEXT NOT NULL);

CREATE TABLE ledger_entries(
  entry_id INTEGER PRIMARY KEY AUTOINCREMENT, txn_id TEXT NOT NULL,
  account_id TEXT NOT NULL REFERENCES accounts(account_id),
  amount_paise INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(txn_id, account_id));   -- last line of defence against double posting
Audit log (switch and bank nodes) and reconciler schema
CREATE TABLE audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, txn_id TEXT,
  event TEXT NOT NULL, detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL UNIQUE);

CREATE TABLE recon_runs(run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT,
  partial INTEGER, scanned INTEGER, auto_actions INTEGER, escalated INTEGER);
CREATE TABLE discrepancies(
  id INTEGER PRIMARY KEY, txn_id TEXT, category TEXT NOT NULL,
  evidence TEXT NOT NULL, explanation TEXT NOT NULL, action TEXT,
  status TEXT NOT NULL CHECK(status IN ('OPEN','AUTO_RESOLVED','UNRESOLVED_MANUAL_REVIEW','ACKNOWLEDGED')),
  first_run TEXT, resolved_run TEXT, note TEXT, UNIQUE(txn_id,category));
CREATE TABLE chain_anchors(run_id TEXT, node TEXT, seq INTEGER, hash TEXT);
hash = SHA256(prev_hash + canonical_json(ts, txn_id, event, detail)). Triggers block UPDATE and DELETE on audit_log and ledger_entries. This is tamper-evident, not tamper-proof: someone with file access could rebuild a chain, which the anchors stored in recon.db help detect.
State machine
State	Meaning	May move to
INITIATED	Durably accepted, nothing sent	PENDING, FAILED
PENDING	Messages in progress; outcome not yet fully acknowledged	CONFIRMED, FAILED
CONFIRMED	Both banks acknowledged posting	REVERSED
FAILED	Both banks acknowledged abort, or nothing was ever sent	terminal
REVERSED	A compensating REVERSAL transaction is CONFIRMED	terminal
Everything else is forbidden, including INITIATED to CONFIRMED, FAILED to anything, CONFIRMED to PENDING or FAILED, and PENDING to REVERSED. UNRESOLVED_MANUAL_REVIEW is an overlay flag, so the five lifecycle states stay exact.
Four guards enforce this:
1.	Code updates with WHERE txn_id=? AND state=? AND version=?.
2.	A database trigger rejects any transition outside the table.
3.	A trigger makes decision write-once.
4.	The CHECK constraints above make CONFIRMED impossible without both acknowledgements.
The API returns settled: true only for CONFIRMED. PENDING with a COMMIT decision still displays as pending. The dispatcher sets PENDING before its first send.
Protocol
1.	POST /payments creates the idempotency row, transaction, both debit and credit prepare messages (debit first) and audit row in one transaction, then returns 202.
2.	Debit prepare places a hold. Credit prepare validates the merchant and records intent.
3.	Both vote yes: the switch writes decision=COMMIT and both commit messages atomically.
4.	A no vote, or the 10 s deadline passing while undecided: the switch writes decision=ABORT, cancels unsent prepares and queues abort to both.
5.	Acknowledgements set debit_ack and credit_ack. When both are set, the state becomes terminal.
6.	A bank never releases a prepared hold on its own. Only the switch decides.
A reversal is a new transaction with roles swapped (debit merchant, credit customer). When it confirms, the same switch transaction marks the original REVERSED.
Concurrency and idempotency rules
•	Every write uses BEGIN IMMEDIATE. Never hold a database transaction across a network call.
•	The hold is one conditional update: UPDATE accounts SET held_paise=held_paise+:amt, version=version+1 WHERE account_id=:id AND status='ACTIVE' AND balance_paise-held_paise>=:amt. One row changed means PREPARED; zero means REJECTED.
•	Client key: same key and same request hash returns the current transaction; same key with a different hash returns 422. Hash covers kind, both accounts and amount.
•	prepare: an existing op returns its stored vote, even if funds have since changed. A different payload returns 409.
•	commit: PREPARED posts; COMMITTED is a no-op acknowledgement; ABORTED, REJECTED or missing returns 409 and goes to review.
•	abort: PREPARED releases; missing inserts an ABORTED tombstone so a late prepare cannot create a hold; COMMITTED returns 409 and goes to review.
•	Outbox retries use exponential backoff with jitter. After 5 attempts (about 15 s) a row is PARKED for reconciliation.
•	One dispatcher and one worker process per node. Multiple dispatchers are out of scope.
Invariants checked after every test
•	I1: ledger entries on each node sum to zero (every posting has a clearing contra-entry).
•	I2: balance = opening + sum(entries) for every account.
•	I3: held equals the sum of PREPARED debits, and available is never negative.
•	I4: at quiescence, issuer clearing plus acquirer clearing is zero. In flight, any difference equals the half-committed transactions.
•	I5: CONFIRMED has one entry pair on each bank; FAILED has none.
Reconciliation algorithm
1.	Check health. If a node is unreachable, mark the run partial and resolve nothing that needs its evidence.
2.	Read the bank snapshots first, then the switch. A commit is sent only after the decision is durable, so this order cannot show a valid commit without its decision.
3.	Verify hash chains and I1 to I3. A failing node gets no automatic repair.
4.	Join all records by txn_id, skipping transactions younger than a 5 s grace period.
5.	Classify using the table below.
6.	Send repairs to the switch, which applies them through the same guarded, idempotent paths.
7.	Re-scan until no auto-resolvable item remains (at most 5 passes). Escalations must appear in two consecutive scans, which filters out snapshot timing.
Switch decision	Bank evidence	Result
COMMIT	Both COMMITTED	Record acks, CONFIRMED
COMMIT	Either still PREPARED	Redrive commit
COMMIT	Either ABORTED, REJECTED or missing	Review
ABORT	Neither COMMITTED	Redrive abort, FAILED
ABORT	Either COMMITTED	Review
none, past deadline	Neither COMMITTED	Decide ABORT
none	Either COMMITTED	Review
no switch record	Any bank record	Review (orphan)
Any mismatch in amount or account, or ledger entries that disagree with op status, also goes to Review. Review means: flag it, show the evidence, move no money. The operator can acknowledge with a note; manual adjustment entries are out of scope.
Chaos faults
Fault	Trigger (API, UI button and pytest fixture)	What it tests
Partition	POST /rules {action:'partition', between:['switch','acquirer']}	PENDING, abort, convergence
Delay ack	{action:'delay_response', verb:'commit', ms:5000, ttl_s:10} with a 2 s client timeout	No false settlement
Drop request	{action:'drop_request', count:N}	Retry
Drop after commit	{action:'drop_response', verb:'commit', count:N}	Receiver idempotency
Duplicate replay	{action:'duplicate', times:5} or resend a client request	Deduplication
Kill / restart	POST :900x/kill then /start	Durability
Crash point	POST /_chaos/crashpoint with after_commit_before_reply or after_decision_before_dispatch	Worst-moment crashes
Split outcome	POST /_chaos/force-abort/{txn_id} on a bank	Manual review path
Chaos and admin endpoints are unauthenticated, bound to localhost and labelled SIMULATION ONLY.
3. Repository Structure
payrecon/
├─ README.md                  setup, demo path, simulated-component labels
├─ ATTRIBUTION.md             libraries, synthetic data, AI use, work timeline
├─ .env.example               non-secret configuration
├─ .gitignore                 excludes .env, databases, node_modules
├─ .gitattributes             forces LF endings for shell scripts
├─ requirements.txt           pinned Python dependencies
├─ docker-compose.yml         five services, named volumes, localhost ports
├─ Dockerfile                 one Python image for all services
├─ common/
│  ├─ db.py                   connections, pragmas, BEGIN IMMEDIATE helper
│  ├─ audit.py                hash-chain append and verify
│  ├─ models.py               Pydantic message contracts
│  └─ hashing.py              canonical JSON and request hash
├─ services/
│  ├─ supervisor.py           node process control: kill and start
│  ├─ switch/
│  │  ├─ app.py               payment, status, reversal, internal APIs
│  │  ├─ lifecycle.py         state transitions and decisions
│  │  ├─ dispatcher.py        outbox delivery, retry, deadline sweep
│  │  ├─ schema.sql           switch tables and triggers
│  │  └─ naive.py             baseline payment path
│  ├─ bank/
│  │  ├─ app.py               prepare, commit, abort, ledger APIs
│  │  ├─ ledger.py            atomic holds and postings
│  │  ├─ schema.sql           resilient tables
│  │  ├─ schema_naive.sql     baseline tables without dedup constraints
│  │  └─ naive.py             baseline apply endpoint
│  ├─ reconciler/
│  │  ├─ app.py               run and review-queue APIs
│  │  ├─ classify.py          pure decision table
│  │  └─ schema.sql           runs, discrepancies, anchors
│  └─ chaos/
│     ├─ app.py               proxy, rule API, static UI
│     └─ rules.py             seeded fault matching
├─ scripts/
│  ├─ run_local.sh            no-Docker fallback
│  ├─ seed.py                 fictional customers and merchants
│  └─ verify_invariants.py    independent check of I1 to I5
├─ tests/                     one file per phase, plus conftest.py fixtures
├─ bench/
│  ├─ workload.py             seeded load and client retries
│  ├─ scenarios.py            S1 to S6
│  ├─ metrics.py              formulas from section 4
│  ├─ run.py                  both modes, JSON/CSV/chart output
│  └─ results/                committed raw outputs
├─ cockpit/src/
│  ├─ App.jsx                 layout and polling
│  ├─ api.js                  service calls
│  └─ panels/                 Nodes, Chaos, Transactions, Ledgers, Review, Metrics
└─ docs/
   ├─ TECHNICAL_REPORT.md     report deliverable
   ├─ ARCHITECTURE.md         Mermaid diagram and boundaries
   ├─ EVALUATION.md           definitions, results, failures
   ├─ DEMO_PLAN.md            script and fallback
   └─ slides/                 presentation
4. Baseline vs. Fault-Tolerant Evaluation Suite
The naive baseline
MODE=naive wipes and reseeds the same services with the baseline schema.
Aspect	Naive	Resilient
Client retry	Creates a new transaction	Idempotency key and fingerprint
Delivery	Direct calls, 3 in-memory retries	Durable outbox
Bank handling	Applies every message	One op per transaction, unique postings
Success rule	CONFIRMED if both calls return OK, otherwise FAILED with no compensation	Decision plus two durable acks
After faults	Nothing	Reconciliation
Kept identical	Balance check and update are atomic; same SQLite settings, timeouts, client retries, workload, seed and fault probabilities	Same
Keeping atomic balance updates in the baseline avoids a strawman: differences come from idempotency, outbox and reconciliation. Fault choice is hash(seed, client_ref, leg, phase, attempt). The resilient protocol sends more messages per payment, so it meets more fault chances; document that.
Scenarios
ID	Scenario	Setup	Pass criteria (resilient)
S1	Normal concurrency	500 payments, 20 customers, 5 merchants, concurrency 50; plus 100 payments of ₹100 against ₹1,000	Invariants hold; exactly 10 of the 100 succeed
S2	Replay storm	50 simultaneous same-key requests; commit messages duplicated 5 times	One transaction, one posting per account
S3	Delayed confirmation	5 s commit response delay, 2 s timeout	Stays PENDING until acked; no extra posting
S4	Mid-flight partition	Cut switch to acquirer for 30 s under load	No false CONFIRMED; all converge after heal
S5	Crash after debit, before ack	Crash point on issuer, then restart	Debit present once; transaction completes
S6	Split outcome	Block issuer commit, force-abort its hold, heal	Flagged for review; no automatic money movement
Run S1 to S5, then a mixed run (10% client replays, 5% dropped requests, 5% dropped responses, 5% delays, one crash, one partition) with 3 seeds. Report median and range.
Metric definitions
A logical request is one user intent, tagged client_ref by the harness and stored in both modes for measurement only. Measure after faults heal and a fixed drain period.
Metric	Formula
Duplicate effects	Sum over (client_ref, account) of max(0, postings − 1), reported separately for debits and credits
Balance discrepancy	Sum over accounts of abs(actual − expected). Expected = opening balance plus one effect for each request the client was told succeeded, none for failed; PENDING is excluded and counted separately
Cross-ledger imbalance	abs(issuer clearing + acquirer clearing)
Lost accepted records	Requests answered 2xx that have no durable transaction record after restart
Stranded accepted	Requests answered 2xx with incomplete money effects that are neither queued for retry nor flagged
Reconciliation success rate	Auto-resolved / all discrepancies detected; list correct escalations separately
Convergence time (ms)	First clean scan time − fault heal time
Accept and settle latency	p50 and p95 of request to 202, and of request to terminal state
Throughput (TPS)	Terminal transactions / wall-clock seconds, with CONFIRMED TPS also shown
Availability	Requests getting a valid response within 3 s / requests sent
Recovery time (ms)	Restart command to first successful health check, and to backlog cleared
metrics.py reads the raw ledgers itself and does not trust service-reported totals. No numbers exist yet; every figure in the report must come from a committed file in bench/results/. The baseline may lose zero records in some runs. Report that as it is.
Limitations to document
•	The switch is a single coordinator. While it is down, no new payments are accepted and prepared holds stay locked.
•	Disk loss or restoring an old database can destroy accepted records. Durability claims cover process crashes; power loss was not tested.
•	A bank node has no replica, so it is unavailable while down.
•	Reconciliation assumes honest nodes. Hash chains do not defend against a malicious operator.
•	Faults are simulated at the application layer on one machine; performance numbers do not predict production.
•	SQLite allows one writer at a time, which caps throughput per node.
Production path: replicated PostgreSQL with synchronous commit, a replicated coordinator or partitioned switch, mTLS and signed messages, a message broker, externally anchored audit hashes, and end-of-day settlement file reconciliation.
5. Execution Roadmap (about 20:00 tonight to 18:00 tomorrow, IST)
Time	Work	Exit gate
20:00–20:30	Approve blueprint; Phase 0	docker compose up shows healthy stubs; first commit
20:30–22:00	Phase 1: bank node	Ledger tests pass
22:00–00:00	Phase 2: switch	A payment and a replay work end to end
00:00–01:30	Phase 3: crashes and concurrency	Kill/restart tests pass
01:30–05:30	Sleep	Do not trade this away
05:30–07:00	Phase 4: chaos proxy	S2 to S5 reproducible
07:00–09:00	Phase 5: reconciler and reversal	S6 flagged, others converge
09:00–10:45	Phase 6: baseline and benchmark	First honest comparison file
10:45–13:00	Phase 7: cockpit and fallback script	Demo runs from buttons
13:00	Cut line and code freeze for features	All mandatory requirements pass
13:00–13:30	Food, buffer, tag mvp	Clean clone runs
13:30–14:15	Final benchmarks	Raw results committed
14:15–15:30	Report, diagram, evaluation, README, attribution	Seven deliverables drafted
15:30–16:15	Slides and demo video	Video plays; rehearsed twice
16:15–17:00	Fresh-clone test, secret scan, links	Submit on Unstop by 17:00
17:00–18:00	Buffer only	Verify the submitted links while logged out
MVP at 13:00: three nodes, lifecycle, idempotency, outbox, crash recovery, partition/delay/replay faults, reconciliation with review queue, baseline benchmark, and one plain dashboard page.
If behind, cut in this order: charts, visual polish, separate customer and merchant tabs, three seeds down to one (and say so), reversal UI button (keep the API). Never cut idempotency, reconciliation, invariant checks or the baseline.
Check tonight what the event rules say about AI assistance, pre-written code and editing a submission after upload. Commit at the end of every phase as timeline evidence.
6. Incremental Build and Verification Workflow
Do not start a phase until the previous gate passes. After each, explain the key mechanism back in your own words; that is your Q&A preparation. If you open a new chat, attach this blueprint and your current repository.
Phase	Files	Verify with
0 Scaffold	Dockerfile, compose, requirements, .gitignore, .gitattributes, health stubs, supervisor	docker compose up -d then curl localhost:8001/health (and 8002, 8003)
1 Bank node	common/*, services/bank/* except naive, seed.py	python -m pytest tests/test_p1_bank.py -v
2 Switch	services/switch/* except naive	python -m pytest tests/test_p2_lifecycle.py -v
3 Durability	supervisor, crash points, verify_invariants.py	python -m pytest tests/test_p3_crash_concurrency.py -v
4 Chaos	services/chaos/*, fixtures	python -m pytest tests/test_p4_chaos.py -v
5 Reconciliation	services/reconciler/*, reversal	python -m pytest tests/test_p5_recon.py -v
6 Evaluation	naive files, bench/*	python -m bench.run --modes naive,resilient --seeds 1,2,3
7 Cockpit	cockpit/*, run_local.sh, static serving	docker compose up -d --build, run every button; then bash scripts/run_local.sh in WSL
8 Submission	docs/*, README, ATTRIBUTION	Fresh clone, follow README only
Prompts to send, one per phase
Phase 0
Blueprint approved. Build Phase 0 exactly as specified: scaffold, compose with named volumes, health stubs and node supervisor, for WSL2. Give full files and the verification commands.
Phase 1
Phase 0 passes. Build Phase 1: common modules and the bank node with its schema, triggers, audit chain, prepare/commit/abort and seeding. Include tests for replay, tombstone, insufficient funds, 100 concurrent holds and invariants I1 to I3. Explain each locking decision.
Phase 2
Phase 1 passes. Build Phase 2: switch schema, idempotency, lifecycle guards, outbox dispatcher and deadline sweeper. Test illegal transitions, same key with a different body, 50 concurrent same-key requests, and no CONFIRMED before both acks.
Phase 3
Phase 2 passes. Build Phase 3: kill/restart control, both crash points and the invariant checker. Prove recovery with real process kills.
Phase 4
Phase 3 passes. Build the chaos proxy with seeded, count-limited and time-limited rules, and tests for partition, delay, drop, drop-after-commit and duplicate.
Phase 5
Phase 4 passes. Build the reconciler with the decision table as a pure function, unit-test every row, add the review queue and the reversal flow, and reproduce S6.
Phase 6
Phase 5 passes. Build the naive baseline and benchmark for S1 to S6 and the mixed run, using the blueprint’s formulas. Export JSON, CSV and one chart. Do not tune anything to flatter either mode.
Phase 7
Phase 6 passes. Build the React + Vite cockpit with scenario buttons, raw ledgers, ledger diff, review queue and metrics read from result files. Add the local fallback script.
Phase 8
Phase 7 passes. Here are my real benchmark files and test output. Draft the report, architecture doc, evaluation, demo plan, slides outline, README and attribution using only these numbers.
7. Technical Defense and Demo Playbook
Deliverables map
Unstop item	Where it comes from
Working prototype	Compose and run_local.sh
Source and setup	README, requirements, seed.py
Technical report	docs/TECHNICAL_REPORT.md: problem, users (customers, merchants, operators), constraints, design, trade-offs, synthetic data, results, limitations, production path
Architecture diagram	docs/ARCHITECTURE.md
Evaluation evidence	docs/EVALUATION.md and bench/results/
Presentation and demo plan	docs/DEMO_PLAN.md, slides, video
Attribution	ATTRIBUTION.md: libraries and licences, seeded fictional data, AI assistance, hackathon-period work
5-minute live demo
Start with seeded data, resilient mode, automatic reconciliation off, and benchmark results already generated.
Time	Action	Say
0:00	Show three nodes and their three database files	“Each owns its records. All money and accounts are fictional.”
0:30	Run Concurrent Load	“Many customers and merchants at once. Settled means both banks acknowledged.”
1:00	Delay Ack 5s, send one payment	“We don’t know yet, so it says PENDING.”
1:30	Replay Last Payment several times	“Same transaction ID, still one debit and one credit.” Show ledger rows.
2:00	Partition Merchant Bank, send payments	“We refuse to guess. New ones abort after the deadline and await acks.”
2:30	Heal partition, arm crash point, send one payment, Restart Node	“The debit committed, then the process died before replying.”
3:15	Run Reconciliation	“Here is every discrepancy, its explanation and the repair.” Show invariant check.
3:55	Split Outcome scenario	“The records contradict each other. We flag it and move no money.”
4:30	Metrics panel	State measured baseline and resilient results, then one limitation.
Partitioned payments abort after 10 s and their undelivered messages park after about 15 s, so keep the partition up for at least 25 s. The crash button heals the partition first, because every payment needs both banks. Parked messages stay parked until Run Reconciliation. If a judge doubts the crash, also show docker compose kill -s SIGKILL issuer. Record a backup video.
Five hard questions
1. Isn’t this just two-phase commit? What if the switch dies? Yes, a simplified 2PC with a durable coordinator. If the switch dies, banks keep prepared holds and wait. On restart it resumes from its database: recorded decisions are redelivered, undecided expired ones are aborted. We accept blocking to avoid conflicting outcomes.
2. Why not Raft?
Consensus keeps replicas of one log available. Our problem is atomic effect across two owners of different accounts. Raft could later replicate the switch to remove its availability bottleneck, but it would not replace prepare and commit across banks.
3. Do you guarantee exactly-once?
Not delivery. Messages are at-least-once. Effects are applied once because the bank records the operation and posting in one transaction, protected by unique constraints.
4. How do you know balances are correct?
Double-entry postings and five invariants, checked from raw ledgers by separate code after each fault test. This is strong test evidence, not a formal proof. Hash chains make casual edits detectable.
5. Why not auto-resolve the split case?
One bank says money moved and the other says it did not, against the protocol’s own rules. Either automatic repair assumes which record is wrong. A human needs outside evidence, so we preserve both records and escalate.
