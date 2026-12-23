-- Switch coordinator resilient schema
-- All money is integer paise. All IDs are text UUIDs. All times are UTC ISO-8601.

CREATE TABLE IF NOT EXISTS transactions(
  txn_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('PAYMENT','REVERSAL')),
  original_txn_id TEXT REFERENCES transactions(txn_id),
  client_id TEXT NOT NULL,
  client_ref TEXT,
  debit_node TEXT NOT NULL,
  debit_account TEXT NOT NULL,
  credit_node TEXT NOT NULL,
  credit_account TEXT NOT NULL,
  amount_paise INTEGER NOT NULL CHECK(amount_paise>0),
  state TEXT NOT NULL CHECK(state IN ('INITIATED','PENDING','CONFIRMED','FAILED','REVERSED')),
  decision TEXT CHECK(decision IN ('COMMIT','ABORT')),
  debit_vote TEXT,
  credit_vote TEXT,
  debit_ack INTEGER NOT NULL DEFAULT 0,
  credit_ack INTEGER NOT NULL DEFAULT 0,
  sent_any INTEGER NOT NULL DEFAULT 0,
  review_status TEXT NOT NULL DEFAULT 'NONE'
    CHECK(review_status IN ('NONE','UNRESOLVED_MANUAL_REVIEW','ACKNOWLEDGED')),
  fail_reason TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  deadline_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK(state NOT IN ('CONFIRMED','REVERSED')
        OR (decision = 'COMMIT' AND debit_ack = 1 AND credit_ack = 1)),
  CHECK(state <> 'FAILED'
        OR (decision = 'ABORT' AND (sent_any = 0 OR (debit_ack = 1 AND credit_ack = 1))))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_live_reversal
  ON transactions(original_txn_id)
  WHERE kind='REVERSAL' AND state<>'FAILED';

CREATE TABLE IF NOT EXISTS idempotency_keys(
  client_id TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  txn_id TEXT NOT NULL REFERENCES transactions(txn_id),
  created_at TEXT NOT NULL,
  PRIMARY KEY(client_id, idem_key)
);

CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT NOT NULL REFERENCES transactions(txn_id),
  target TEXT NOT NULL,
  verb TEXT NOT NULL CHECK(verb IN ('prepare','commit','abort')),
  payload TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PENDING','DONE','PARKED','CANCELLED')),
  last_error TEXT,
  UNIQUE(txn_id, target, verb)
);

CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  txn_id TEXT,
  event TEXT NOT NULL,
  detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL UNIQUE
);

CREATE TRIGGER IF NOT EXISTS trg_txns_legal_transition
BEFORE UPDATE OF state ON transactions
WHEN OLD.state <> NEW.state
  AND NOT (
    (OLD.state = 'INITIATED' AND NEW.state IN ('PENDING','FAILED'))
    OR (OLD.state = 'PENDING' AND NEW.state IN ('CONFIRMED','FAILED'))
    OR (OLD.state = 'CONFIRMED' AND NEW.state = 'REVERSED')
  )
BEGIN
  SELECT RAISE(ABORT, 'illegal state transition');
END;

CREATE TRIGGER IF NOT EXISTS trg_txns_decision_write_once
BEFORE UPDATE OF decision ON transactions
WHEN OLD.decision IS NOT NULL AND NEW.decision IS NOT OLD.decision
BEGIN
  SELECT RAISE(ABORT, 'decision is write-once');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'audit_log is append-only: DELETE forbidden');
END;
