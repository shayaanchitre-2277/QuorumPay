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
          <div className="muted" style={{ fontSize: 12 }}>
            Loaded directly from committed <code>bench/results/benchmark_summary.csv</code> &amp; <code>benchmark_raw.json</code>.
            {data?.raw?.generated_at && <> Generated: <span className="mono">{data.raw.generated_at}</span></>}
          </div>
        </div>
      </div>

      {error && <div className="toast toast-err">Could not load benchmark results: {error}</div>}

      {mixedSummary && (
        <div className="grid-2" style={{ marginBottom: 14 }}>
          <div className="card" style={{ borderColor: 'rgba(34,197,94,0.4)' }}>
            <strong style={{ color: '#4ade80' }}>Correctness Wins (MIXED 3-Seed Median)</strong>
            <div className="mono" style={{ fontSize: 12.5, marginTop: 6 }}>
              <div>Duplicate debits: <strong>{mixedSummary.resilient?.duplicate_debits?.median}</strong> vs naive <span style={{ color: '#fca5a5' }}>{mixedSummary.naive?.duplicate_debits?.median}</span> (range {mixedSummary.naive?.duplicate_debits?.min}–{mixedSummary.naive?.duplicate_debits?.max})</div>
              <div>Duplicate credits: <strong>{mixedSummary.resilient?.duplicate_credits?.median}</strong> vs naive <span style={{ color: '#fca5a5' }}>{mixedSummary.naive?.duplicate_credits?.median}</span></div>
              <div>Balance discrepancy: <strong>{formatINR(mixedSummary.resilient?.balance_discrepancy_paise?.median)}</strong> vs naive <span style={{ color: '#fca5a5' }}>{formatINR(mixedSummary.naive?.balance_discrepancy_paise?.median)}</span></div>
              <div>Stranded accepted: <strong>{mixedSummary.resilient?.stranded_accepted?.median}</strong> vs naive <span style={{ color: '#fca5a5' }}>{mixedSummary.naive?.stranded_accepted?.median}</span></div>
            </div>
          </div>
          <div className="card" style={{ borderColor: 'rgba(245,158,11,0.4)' }}>
            <strong style={{ color: '#fbbf24' }}>Honest Cost Trade-offs (Durable 2PC + Outbox)</strong>
            <div className="mono" style={{ fontSize: 12.5, marginTop: 6 }}>
              <div>Throughput TPS (MIXED): <strong>{mixedSummary.resilient?.throughput_tps?.median}</strong> vs naive {mixedSummary.naive?.throughput_tps?.median}</div>
              <div>Settle p50 (MIXED): <strong>{mixedSummary.resilient?.settle_p50_ms?.median} ms</strong> vs naive {mixedSummary.naive?.settle_p50_ms?.median} ms</div>
              <div>202 Accept p50 (MIXED): <strong>{mixedSummary.resilient?.accept_p50_ms?.median} ms</strong> vs naive {mixedSummary.naive?.accept_p50_ms?.median} ms</div>
              <div>Availability (within 3s): <strong>{mixedSummary.resilient?.availability_pct?.median}%</strong> vs naive {mixedSummary.naive?.availability_pct?.median}%</div>
            </div>
          </div>
        </div>
      )}

      {data?.charts?.length > 0 && (
        <div className="grid-2" style={{ marginBottom: 14 }}>
          {data.charts.map((name) => (
            <div key={name} className="card">
              <div className="mono muted" style={{ fontSize: 11.5, marginBottom: 6 }}>{name}</div>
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
                <td className="mono"><strong>{r.scenario}</strong></td>
                <td><span className={`pill ${r.mode === 'resilient' ? 'pill-green' : 'pill-red'}`}>{r.mode}</span></td>
                <td className="mono">{r.seed}</td>
                <td className="num mono">{r.duplicate_debits} / {r.duplicate_credits}</td>
                <td className="num mono">{r.balance_discrepancy_paise !== '' ? formatINR(r.balance_discrepancy_paise) : '—'}</td>
                <td className="num mono">{r.cross_ledger_imbalance_paise !== '' ? formatINR(r.cross_ledger_imbalance_paise) : '—'}</td>
                <td className="num mono">{r.stranded_accepted || '—'}</td>
                <td className="num mono">{r.accept_p50_ms || '—'}</td>
                <td className="num mono">{r.settle_p50_ms || '—'}</td>
                <td className="num mono">{r.throughput_tps || '—'}</td>
                <td className="num mono">{r.availability_pct || '—'}</td>
                <td>
                  {r.invariants_ok ? (
                    <span className={`pill ${r.invariants_ok === 'True' ? 'pill-green' : 'pill-red'}`}>
                      {r.invariants_ok}
                    </span>
                  ) : '—'}
                </td>
                <td className="muted" style={{ fontSize: 11.5 }}>{r.notes}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
