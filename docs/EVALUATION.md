# Evaluation Report — Naive Baseline vs. QuorumPay Resilient

All figures below come verbatim from [`../bench/results/benchmark_summary.csv`](../bench/results/benchmark_summary.csv) and [`../bench/results/benchmark_raw.json`](../bench/results/benchmark_raw.json) (generated `2026-12-23T17:21:42.674203Z` via `docker compose run --rm tools python -m bench.run --modes naive,resilient --seeds 1,2,3`). No metrics were edited, tuned, or cherry-picked.

Claim scope: **zero duplicate effects and zero unexplained discrepancy after convergence, in our tested fault set**. Invariants `I1`–`I5` are verified by automated tests and runtime checks (not a formal mathematical proof).

---

## Fair, Non-Strawman Baseline Design

*Naive is intentionally a strong, non-strawman baseline (retaining SQLite WAL, `synchronous=FULL`, and atomic conditional debit checks); the measured delta isolates the exact marginal value of idempotency, transactional outbox, 2PC holds, and deterministic reconciliation.*

To avoid comparing against a broken strawman, `MODE=naive` and `MODE=resilient` keep these mechanics **identical**:

- SQLite `WAL` mode, `synchronous=FULL`, `busy_timeout=10000`, `foreign_keys=ON`, and per-process `write_tx` locking.
- Atomic conditional debit balance check/update (`balance_paise - held_paise >= :amt`) with DB `CHECK` constraint.
- Same `2.0s` outbound HTTP timeout, same `http://chaos:8100/to/{target}/{path}` proxy route, and same `X-Source`, `X-Leg`, `X-Client-Ref`, `X-Attempt` headers so the deterministic seeded schedule (`SHA256(seed:client_ref:leg:phase:attempt)`) hits both modes reproducibly.
- Same seeded accounts (`cust-01`..`cust-20`, `cust-race`, `merch-01`..`merch-05`, `CLEARING`), workload, and client retries.

| Aspect | Naive (`MODE=naive`) | Resilient (`MODE=resilient`) |
|---|---|---|
| Client retry | Ignores `Idempotency-Key`; creates new `txn_id` | `(client_id, idem_key)` + SHA-256 request fingerprint |
| Delivery | Direct HTTP calls, 3 in-memory retries | Durable transactional outbox + jittered backoff (5 attempts) |
| Bank handling | Applies every message; no `UNIQUE(txn_id, account_id)` | Idempotent `ops` table, abort tombstones, `UNIQUE(txn_id, account_id)` |
| Settlement rule | `CONFIRMED` if both return 200; else `FAILED` with no compensation | Write-once `decision` + dual durable acks |
| Post-fault recovery | None | Bank-first reconciler with 2-scan escalation filter |

*Note on fault exposure:* the resilient protocol sends more messages per payment (prepare + commit/abort legs) than the naive protocol (`apply` legs only), so under probabilistic fault schedules it encounters **more** fault opportunities per logical request.

---

## Metric Formulas (Computed Directly from Raw SQLite Files)

`bench/metrics.py` opens `switch.db`, `issuer.db`, `acquirer.db`, and `reconciler.db` directly with `PRAGMA query_only=ON` (never trusting service API totals), mapping every ledger row back to `client_ref`:

- **Duplicate effects (`dup_d`, `dup_c`):** $\sum_{(\text{client\_ref}, \text{account})} \max(0, \text{postings} - 1)$, excluding `CLEARING` contra-entries, counted separately for issuer debits and acquirer credits.
- **Balance discrepancy (paise):** $\sum_{\text{account}} |\text{actual} - \text{expected}|$, where `expected = opening + one effect per logical request told succeeded, none for failed` (`PENDING` excluded and reported separately).
- **Cross-ledger imbalance (paise):** $|\text{issuer.CLEARING} + \text{acquirer.CLEARING}|$.
- **Lost accepted records:** HTTP `2xx` requests whose `txn_id` has no durable row in `switch.transactions` after restart/drain.
- **Stranded accepted:** HTTP `2xx` requests with incomplete money effects (one leg posted, or `CONFIRMED` missing postings) that are neither `PENDING` in `outbox` nor flagged for review.
- **Reconciliation success rate:** `AUTO_RESOLVED / all detected discrepancies` (`correct_escalations` reported separately).
- **Convergence time (ms):** first clean scan completion minus fault-heal timestamp.
- **Accept / Settle latency (ms):** `p50` and `p95` of request→`200`/`202` and `created_at`→terminal `updated_at`.
- **Throughput (TPS):** terminal txns / wall-clock seconds (`confirmed_tps` also shown).
- **Availability (%):** requests returning a valid `2xx` response within `3.0s` / requests sent × 100.
- **Recovery time (ms):** restart command → first healthy `200` (`recovery_health_ms`), and → backlog cleared (`recovery_backlog_ms`).

---

## Standalone Scenarios (S1–S6, Seed `1`)

| Scenario | Mode | Req | Logical | Txns | Conf | Pend | Dup D/C | Bal Disc (paise) | X-Imb (paise) | Stranded | Recon Rate | Esc | Conv (ms) | Acc p50 / p95 (ms) | Set p50 / p95 (ms) | TPS / Conf | Avail % | Inv OK | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| **S1** | naive | 600 | 600 | 600 | 510 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | — | 833.43 / 1371.01 | 350.68 / 579.86 | 42.22 / 35.89 | 100.0 | True | `race_100x100_confirmed=10/10` |
| **S1** | resilient | 600 | 600 | 600 | 510 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | — | 80.66 / 178.26 | 1511.86 / 2457.93 | 23.76 / 20.2 | 100.0 | True | `race_100x100_confirmed=10/10` |
| **S2** | naive | 50 | 1 | 50 | 50 | 0 | 249 / 249 | 4980000 | 0 | 0 | — | 0 | — | 1789.69 / 1949.41 | 1399.24 / 1514.85 | 24.39 / 24.39 | 100.0 | False | `50x_same_key + 5x_dup_apply` |
| **S2** | resilient | 50 | 1 | 1 | 1 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | — | 48.06 / 72.47 | 120.43 / 120.43 | 6.35 / 6.35 | 100.0 | True | `50x_same_key + 5x_dup_commit` |
| **S3** | naive | 1 | 1 | 1 | 1 | 0 | 0 / 1 | 12000 | 12000 | 0 | — | 0 | — | 2295.78 / 2295.78 | 2284.43 / 2284.43 | 0.44 / 0.44 | 100.0 | False | `5000ms_delay_apply_2s_timeout` |
| **S3** | resilient | 1 | 1 | 1 | 1 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | — | 8.48 / 8.48 | 2406.79 / 2406.79 | 0.38 / 0.38 | 100.0 | True | `5000ms_delay_commit_2s_timeout` |
| **S4** | naive | 10 | 10 | 10 | 0 | 0 | 0 / 0 | 26800 | 26800 | 10 | — | 0 | — | 1888.67 / 1902.59 | 1842.76 / 1859.49 | 0.31 / 0.0 | 100.0 | False | `30s_partition_switch_acquirer` |
| **S4** | resilient | 10 | 10 | 10 | 0 | 0 | 0 / 0 | 0 | 0 | 0 | 1.0 | 0 | 570.92 | 34.31 / 42.28 | 31204.34 / 31269.0 | 0.33 / 0.0 | 100.0 | True | `30s_partition_switch_acquirer` |
| **S5** | naive | 1 | 1 | 1 | 1 | 0 | 1 / 0 | 15000 | 15000 | 0 | — | 0 | — | 1803.01 / 1803.01 | 1793.67 / 1793.67 | 0.55 / 0.55 | 100.0 | False | `recovery_health_ms=729.05` |
| **S5** | resilient | 1 | 1 | 1 | 1 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | 45.28 | 9.99 / 9.99 | 1172.3 / 1172.3 | 0.7 / 0.7 | 100.0 | True | `recovery_health_ms=732.82`, `backlog=1304.63` |
| **S6** | naive | 0 | 0 | 0 | 0 | 0 | 0 / 0 | 0 | 0 | 0 | — | 0 | — | — | — | 0.0 / 0.0 | 100.0 | True | `N/A: naive has no prepare/hold or reconciler` |
| **S6** | resilient | 1 | 1 | 1 | 0 | 1 | 0 / 0 | 25000 | 25000 | 0 | 0.0 | 1 | 20544.38 | 8.59 / 8.59 | — | 0.0 / 0.0 | 100.0 | True | `intentional_split_escalated_to_manual_review` |

*Key S6 honesty note:* `S6` deliberately aborts `issuer`'s hold after `acquirer` commits, creating a real `25000` paise (`₹250.00`) imbalance. QuorumPay refuses to auto-repair it, reports `correct_escalations=1`, `stranded_accepted=0`, and preserves the exact `₹250.00` evidence for human review.

---

## MIXED Scenario (Seeds `1, 2, 3` + Median & Range)

Setup: 60 payments across 20 customers and 5 merchants, `10%` client replays, `5%` `drop_request`, `5%` `drop_response`, `5%` `delay_response` (`3000ms`), 1 real `issuer` `os._exit(137)` crash + restart, and 1 temporary `15s` `switch <-> acquirer` partition.

| Mode | Seed | Req | Logical | Txns | Conf | Dup D/C | Bal Disc (p) | X-Imb (p) | Lost | Stranded | Recon Rate | Conv (ms) | Acc p50 / p95 (ms) | Set p50 / p95 (ms) | TPS / Conf | Avail % | Health / Backlog (ms) | Inv OK |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| naive | 1 | 60 | 57 | 60 | 40 | 14 / 7 | 123000 | 82400 | 0 | 20 | — | — | 920.54 / 2635.49 | 892.36 / 2620.55 | 2.19 / 1.46 | 95.0 | 724.64 / — | False |
| naive | 2 | 60 | 54 | 60 | 40 | 13 / 5 | 97700 | 65700 | 0 | 20 | — | — | 964.12 / 2427.92 | 884.54 / 2304.52 | 2.13 / 1.42 | 96.67 | 726.98 / — | False |
| naive | 3 | 60 | 55 | 60 | 40 | 10 / 9 | 141400 | 75200 | 0 | 20 | — | — | 1439.99 / 2428.66 | 1374.14 / 2359.63 | 2.38 / 1.58 | 98.33 | 716.62 / — | False |
| **naive** | **median** | — | — | — | — | **13.0 / 7.0** | **123000.0** | **75200.0** | **0.0** | **20.0** | — | — | **964.12 / 2428.66** | **892.36 / 2359.63** | **2.19 / 1.46** | **96.67** | — | — |
| resilient | 1 | 60 | 57 | 57 | 34 | 0 / 0 | 0 | 0 | 0 | 0 | 1.0 | 30930.66 | 37.26 / 65.65 | 17486.35 / 52779.51 | 1.11 / 0.66 | 100.0 | 717.41 / 46744.43 | True |
| resilient | 2 | 60 | 54 | 54 | 26 | 0 / 0 | 0 | 0 | 0 | 0 | 1.0 | 31123.22 | 40.81 / 71.03 | 48849.32 / 49191.39 | 1.13 / 0.54 | 100.0 | 831.21 / 47076.07 | True |
| resilient | 3 | 60 | 55 | 55 | 28 | 0 / 0 | 0 | 0 | 0 | 0 | — | 1894.66 | 47.22 / 73.95 | 20709.81 / 20924.98 | 2.68 / 1.37 | 100.0 | 826.65 / 17840.72 | True |
| **resilient** | **median** | — | — | — | — | **0.0 / 0.0** | **0.0** | **0.0** | **0.0** | **0.0** | — | **30930.66** | **40.81 / 71.03** | **20709.81 / 49191.39** | **1.13 / 0.66** | **100.0** | — | — |

**MIXED Ranges (min–max across seeds 1, 2, 3):**
- Naive: `duplicate_debits` `[10.0, 14.0]`, `duplicate_credits` `[5.0, 9.0]`, `balance_discrepancy_paise` `[97700.0, 141400.0]`, `cross_ledger_imbalance_paise` `[65700.0, 82400.0]`, `stranded_accepted` `[20.0, 20.0]`, `availability_pct` `[95.0, 98.33]`, `throughput_tps` `[2.13, 2.38]`.
- Resilient: `duplicate_debits` `[0.0, 0.0]`, `duplicate_credits` `[0.0, 0.0]`, `balance_discrepancy_paise` `[0.0, 0.0]`, `cross_ledger_imbalance_paise` `[0.0, 0.0]`, `stranded_accepted` `[0.0, 0.0]`, `availability_pct` `[100.0, 100.0]`, `throughput_tps` `[1.11, 2.68]`.

*Why `MIXED/resilient` seed 3 shows `reconciliation_success_rate: —`:* in seed 3, the switch outbox retries cleared the transient drops, crash, and partition before any row needed reconciler repair (`convergence_time_ms: 1894.66`, `invariants_ok: true`), so zero discrepancies were detected and the ratio denominator was zero.

---

## Comparison Charts

![Fault Comparison — Naive vs Resilient](../bench/results/comparison_faults.png)

![Latency & Throughput Trade-off — Naive vs Resilient](../bench/results/comparison_latency.png)

---

## Honest Trade-offs & Observations

1. **Zero lost accepted records in both modes:** Because the naive baseline uses SQLite WAL with `synchronous=FULL` and does not crash `switch`, both modes recorded `0` lost accepted records across every scenario. We report this plainly instead of hiding it.
2. **Real TPS and settle-latency cost:** In `S1` (no faults), `naive` achieves higher raw throughput (`42.22` vs `23.76` TPS) and faster settle `p95` (`579.86ms` vs `2457.93ms`) because it performs two direct calls rather than durable outbox + prepare/commit phases. Under `MIXED` faults, `resilient` trades lower median TPS (`1.13` vs `2.19`) and higher settle `p50` (`20709.81ms` vs `892.36ms`) because it waits safely during partitions rather than failing half-posted payments.
3. **Why accept latency and availability improved:** Returning `202 Accepted` immediately after durable local commit yields `40.81ms` median accept latency (`100.0%` availability ≤ 3s) vs. `964.12ms` (`96.67%` availability) when the naive switch blocks HTTP callers on downstream retries.
