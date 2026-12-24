import React, { useEffect, useState } from 'react';
import { api, formatINR } from '../api.js';

export default function MetricsPanel() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    let active = true;
    api
      .getBenchResults()
      .then((res) => {
        if (active) setData(res);
      })
      .catch((err) => {
        if (active) setError(err.message);
      });
    return () => {
      active = false;
    };
  }, []);

  const rows = data?.summary || [];
  const mixedSummary = data?.raw?.mixed_summary;

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">Naive vs. Resilient Evaluation Results (Real Measured Outputs)</h2>
          <div className="panel-subtitle">
            Loaded directly from committed <code>bench/results/benchmark_summary.csv</code> &amp; <code>benchmark_raw.json</code>.
            {data?.raw?.generated_at && <> Generated: <span className="tabular">{data.raw.generated_at}</span></>}
          </div>
        </div>
      </div>

      {error && <div className="toast toast-err">Could not load benchmark results: {error}</div>}

      {mixedSummary && (
        <div className="grid-2" style={{ marginBottom: 18 }}>
          <div className="summary-block summary-block-green">
            <strong className="text-green">Correctness Wins (MIXED 3-Seed Median)</strong>
            <div className="summary-lines">
              <div>Duplicate debits: <strong>{mixedSummary.resilient?.duplicate_debits?.median}</strong> vs naive <span className="text-red">{mixedSummary.naive?.duplicate_debits?.median}</span> (range {mixedSummary.naive?.duplicate_debits?.min}–{mixedSummary.naive?.duplicate_debits?.max})</div>
              <div>Duplicate credits: <strong>{mixedSummary.resilient?.duplicate_credits?.median}</strong> vs naive <span className="text-red">{mixedSummary.naive?.duplicate_credits?.median}</span></div>
              <div>Balance discrepancy: <strong>{formatINR(mixedSummary.resilient?.balance_discrepancy_paise?.median)}</strong> vs naive <span className="text-red">{formatINR(mixedSummary.naive?.balance_discrepancy_paise?.median)}</span></div>
              <div>Stranded accepted: <strong>{mixedSummary.resilient?.stranded_accepted?.median}</strong> vs naive <span className="text-red">{mixedSummary.naive?.stranded_accepted?.median}</span></div>
            </div>
          </div>
          <div className="summary-block summary-block-amber">
            <strong className="text-amber">Honest Cost Trade-offs (Durable 2PC + Outbox)</strong>
            <div className="summary-lines">
              <div>Throughput TPS (MIXED): <strong>{mixedSummary.resilient?.throughput_tps?.median}</strong> vs naive {mixedSummary.naive?.throughput_tps?.median}</div>
              <div>Settle p50 (MIXED): <strong>{mixedSummary.resilient?.settle_p50_ms?.median} ms</strong> vs naive {mixedSummary.naive?.settle_p50_ms?.median} ms</div>
              <div>202 Accept p50 (MIXED): <strong>{mixedSummary.resilient?.accept_p50_ms?.median} ms</strong> vs naive {mixedSummary.naive?.accept_p50_ms?.median} ms</div>
              <div>Availability (within 3s): <strong>{mixedSummary.resilient?.availability_pct?.median}%</strong> vs naive {mixedSummary.naive?.availability_pct?.median}%</div>
            </div>
          </div>
        </div>
      )}

      {data?.charts?.length > 0 && (
        <div className="grid-2" style={{ marginBottom: 18 }}>
          {data.charts.map((name) => (
            <div key={name} className="sub-section">
              <div className="muted text-sm" style={{ marginBottom: 6 }}>{name}</div>
              <img className="chart-img" src={`/bench-charts/${name}`} alt={name} />
            </div>
          ))}
        </div>
      )}

      <div className="table-wrap scroll-box" style={{ maxHeight: 440 }}>
        <table>
          <thead>
            <tr>
              <th>Scenario</th>
              <th>Mode</th>
              <th>Seed</th>
              <th className="num">Dup D/C</th>
              <th className="num">Bal Disc (₹)</th>
              <th className="num">X-Imb (₹)</th>
              <th className="num">Stranded</th>
              <th className="num">Acc p50</th>
              <th className="num">Set p50</th>
              <th className="num">TPS</th>
              <th className="num">Avail %</th>
              <th>Inv OK</th>
              <th>Notes</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, idx) => (
              <tr key={`${r.scenario}-${r.mode}-${r.seed}-${idx}`}>
                <td><strong>{r.scenario}</strong></td>
                <td>
                  <span className={`status-text ${r.mode === 'resilient' ? 'st-green' : 'st-red'}`}>
                    <span className="dot" aria-hidden="true" />
                    {r.mode}
                  </span>
                </td>
                <td className="tabular">{r.seed}</td>
                <td className="num tabular">{r.duplicate_debits} / {r.duplicate_credits}</td>
                <td className="num tabular">{r.balance_discrepancy_paise !== '' ? formatINR(r.balance_discrepancy_paise) : '—'}</td>
                <td className="num tabular">{r.cross_ledger_imbalance_paise !== '' ? formatINR(r.cross_ledger_imbalance_paise) : '—'}</td>
                <td className="num tabular">{r.stranded_accepted || '—'}</td>
                <td className="num tabular">{r.accept_p50_ms || '—'}</td>
                <td className="num tabular">{r.settle_p50_ms || '—'}</td>
                <td className="num tabular">{r.throughput_tps || '—'}</td>
                <td className="num tabular">{r.availability_pct || '—'}</td>
                <td>
                  {r.invariants_ok ? (
                    <span className={`status-text ${r.invariants_ok === 'True' ? 'st-green' : 'st-red'}`}>
                      <span className="dot" aria-hidden="true" />
                      {r.invariants_ok}
                    </span>
                  ) : '—'}
                </td>
                <td className="muted text-sm">{r.notes}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
