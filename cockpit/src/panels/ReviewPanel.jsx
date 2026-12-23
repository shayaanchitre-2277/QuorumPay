import React, { useState } from 'react';
import { api } from '../api.js';

export default function ReviewPanel({ discrepancies, runs, onRefresh, notify }) {
  const [notes, setNotes] = useState({});
  const [expanded, setExpanded] = useState({});
  const [busyId, setBusyId] = useState(null);

  const items = discrepancies || [];
  const unresolvedCount = items.filter((d) => d.status === 'UNRESOLVED_MANUAL_REVIEW').length;

  const handleAck = async (id) => {
    const note = (notes[id] || '').trim();
    if (!note) {
      notify('Enter an operator note before acknowledging.', 'err');
      return;
    }
    setBusyId(id);
    try {
      await api.ackDiscrepancy(id, note);
      notify(`Discrepancy #${id} acknowledged. Zero money moved automatically.`, 'ok');
      await onRefresh();
    } catch (err) {
      notify(`Acknowledge failed: ${err.message}`, 'err');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">
            Manual Review Queue ({unresolvedCount} unresolved / {items.length} total)
          </h2>
          <div className="muted" style={{ fontSize: 12 }}>
            Escalated only — no money moved automatically. Human verification requires external bank evidence.
          </div>
        </div>
        <button
          className="btn btn-success"
          onClick={async () => {
            try {
              const res = await api.runReconcile(0);
              notify(`Reconcile complete: scanned=${res.scanned}, auto_actions=${res.auto_actions}, escalated=${res.escalated}.`, 'ok');
              await onRefresh();
            } catch (err) {
              notify(`Reconcile failed: ${err.message}`, 'err');
            }
          }}
        >
          Run Reconciliation
        </button>
      </div>

      {items.length === 0 ? (
        <div className="card muted">No discrepancies recorded yet.</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {items.map((d) => {
            const pillCls =
              d.status === 'UNRESOLVED_MANUAL_REVIEW'
                ? 'pill-red'
                : d.status === 'AUTO_RESOLVED' || d.status === 'ACKNOWLEDGED'
                ? 'pill-green'
                : 'pill-amber';
            return (
              <div key={d.id} className="card">
                <div className="card-title-row">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <span className={`pill ${pillCls}`}>{d.status}</span>
                    <strong>{d.category}</strong>
                    <span className="mono muted" style={{ fontSize: 12 }}>txn: {d.txn_id}</span>
                  </div>
                  <button
                    className="btn btn-sm"
                    onClick={() => setExpanded((p) => ({ ...p, [d.id]: !p[d.id] }))}
                  >
                    {expanded[d.id] ? 'Hide Evidence' : 'Inspect Evidence'}
                  </button>
                </div>
                <div style={{ fontSize: 13, marginBottom: 6 }}>{d.explanation}</div>
                {d.note && (
                  <div className="mono" style={{ fontSize: 12, color: '#86efac', marginBottom: 6 }}>
                    Operator note: {d.note}
                  </div>
                )}
                {expanded[d.id] && (
                  <pre className="json-box">{JSON.stringify(d.evidence, null, 2)}</pre>
                )}
                {d.status === 'UNRESOLVED_MANUAL_REVIEW' && (
                  <div style={{ display: 'flex', gap: 8, marginTop: 10, flexWrap: 'wrap', alignItems: 'center' }}>
                    <input
                      className="input"
                      style={{ flex: 1, minWidth: 240 }}
                      placeholder="Operator note (e.g. verified against external settlement file)"
                      value={notes[d.id] || ''}
                      onChange={(e) => setNotes((p) => ({ ...p, [d.id]: e.target.value }))}
                    />
                    <button
                      className="btn btn-primary btn-sm"
                      disabled={busyId === d.id}
                      onClick={() => handleAck(d.id)}
                    >
                      {busyId === d.id ? 'Saving…' : 'Acknowledge with Note'}
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {runs && runs.length > 0 && (
        <div className="card" style={{ marginTop: 14 }}>
          <strong style={{ fontSize: 13 }}>Recent Reconciliation Runs</strong>
          <div className="table-wrap" style={{ marginTop: 8 }}>
            <table>
              <thead>
                <tr><th>Started</th><th>Partial</th><th className="num">Scanned</th><th className="num">Auto</th><th className="num">Escalated</th></tr>
              </thead>
              <tbody>
                {runs.slice(0, 8).map((r) => (
                  <tr key={r.run_id}>
                    <td className="mono muted">{String(r.started_at || '').slice(11, 19)}</td>
                    <td><span className={`pill ${r.partial ? 'pill-amber' : 'pill-green'}`}>{r.partial ? 'PARTIAL' : 'FULL'}</span></td>
                    <td className="num mono">{r.scanned}</td>
                    <td className="num mono">{r.auto_actions}</td>
                    <td className="num mono">{r.escalated}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
}
