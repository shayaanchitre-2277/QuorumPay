-- Bank node NAIVE baseline schema (for fair comparison in MODE=naive).
-- Kept identical: SQLite WAL, synchronous=FULL, busy_timeout=10000, atomic balance CHECK.
-- Removed intentionally per BLUEPRINT Section 4:
--   * No UNIQUE(txn_id, account_id) on ledger_entries
--   * No deduplication via ops
--   * No append-only triggers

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
  side TEXT NOT NULL,
  account_id TEXT NOT NULL,
  amount_paise INTEGER NOT NULL,
  request_hash TEXT NOT NULL,
  status TEXT NOT NULL,
  reason TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_entries(
  entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT NOT NULL,
  account_id TEXT NOT NULL REFERENCES accounts(account_id),
  amount_paise INTEGER NOT NULL,
  created_at TEXT NOT NULL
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
