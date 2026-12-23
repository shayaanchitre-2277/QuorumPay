-- Reconciler service schema (runs, discrepancies, chain anchors)

CREATE TABLE IF NOT EXISTS recon_runs(
  run_id TEXT PRIMARY KEY,
  started_at TEXT,
  finished_at TEXT,
  partial INTEGER,
  scanned INTEGER,
  auto_actions INTEGER,
  escalated INTEGER
);

CREATE TABLE IF NOT EXISTS discrepancies(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_id TEXT,
  category TEXT NOT NULL,
  evidence TEXT NOT NULL,
  explanation TEXT NOT NULL,
  action TEXT,
  status TEXT NOT NULL CHECK(status IN ('OPEN','AUTO_RESOLVED','UNRESOLVED_MANUAL_REVIEW','ACKNOWLEDGED')),
  first_run TEXT,
  resolved_run TEXT,
  note TEXT,
  UNIQUE(txn_id, category)
);

CREATE TABLE IF NOT EXISTS chain_anchors(
  run_id TEXT,
  node TEXT,
  seq INTEGER,
  hash TEXT
);
