-- Bank node resilient schema (issuer and acquirer)
-- All money is integer paise. All IDs are text UUIDs. All times are UTC ISO-8601.

CREATE TABLE IF NOT EXISTS accounts(
  account_id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK(type IN ('CUSTOMER','MERCHANT','CLEARING')),
  opening_paise INTEGER NOT NULL,
  balance_paise INTEGER NOT NULL,
  held_paise INTEGER NOT NULL DEFAULT 0 CHECK(held_paise>=0),
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  version INTEGER NOT NULL DEFAULT 0,
  CHECK(type='CLEARING' OR balance_paise-held_paise>=0)
);

CREATE TABLE IF NOT EXISTS ops(
  txn_id TEXT PRIMARY KEY,
  side TEXT NOT NULL CHECK(side IN ('DEBIT','CREDIT')),
  account_id TEXT NOT NULL,
  amount_paise INTEGER NOT NULL,
  request_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PREPARED','REJECTED','COMMITTED','ABORTED')),
  reason TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_entries(
  entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT NOT NULL,
  account_id TEXT NOT NULL REFERENCES accounts(account_id),
  amount_paise INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(txn_id, account_id)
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

CREATE TRIGGER IF NOT EXISTS trg_ledger_entries_no_update
BEFORE UPDATE ON ledger_entries
BEGIN
  SELECT RAISE(ABORT, 'ledger_entries is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_ledger_entries_no_delete
BEFORE DELETE ON ledger_entries
BEGIN
  SELECT RAISE(ABORT, 'ledger_entries is append-only: DELETE forbidden');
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
