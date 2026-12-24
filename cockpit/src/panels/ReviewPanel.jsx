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
          <div className="panel-subtitle">
            Escalated only — no money moved automatically. Human verification requires external bank evidence.
          </div>
        </div>
        <button
          className="btn btn-accent"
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
        <div className="muted text-base" style={{ padding: '8px 0' }}>No discrepancies recorded yet.</div>
      ) : (
        <div className="review-list">
          {items.map((d) => {
            const stCls =
              d.status === 'UNRESOLVED_MANUAL_REVIEW'
                ? 'st-red'
                : d.status === 'AUTO_RESOLVED' || d.status === 'ACKNOWLEDGED'
                ? 'st-green'
                : 'st-amber';
            const unresolved = d.status === 'UNRESOLVED_MANUAL_REVIEW';
            return (
              <div
                key={d.id}
                className={unresolved ? 'review-item review-item-unresolved' : 'review-item'}
              >
                <div className="review-top">
                  <div className="review-meta">
                    <span className={`status-text ${stCls}`}>
                      <span className="dot" aria-hidden="true" />
                      {d.status}
                    </span>
                    <strong>{d.category}</strong>
                    <span className="muted text-sm">txn: <span className="mono">{d.txn_id}</span></span>
                  </div>
                  <button
                    className="btn"
                    onClick={() => setExpanded((p) => ({ ...p, [d.id]: !p[d.id] }))}
                  >
                    {expanded[d.id] ? 'Hide Evidence' : 'Inspect Evidence'}
                  </button>
                </div>
                <div className="text-base" style={{ marginBottom: 6 }}>{d.explanation}</div>
                {d.note && (
                  <div className="review-note">
                    Operator note: {d.note}
                  </div>
                )}
                {expanded[d.id] && (
                  <pre className="json-box">{JSON.stringify(d.evidence, null, 2)}</pre>
                )}
                {unresolved && (
                  <div className="review-actions">
                    <input
                      className="input"
                      style={{ flex: 1, minWidth: 240 }}
                      placeholder="Operator note (e.g. verified against external settlement file)"
                      value={notes[d.id] || ''}
                      onChange={(e) => setNotes((p) => ({ ...p, [d.id]: e.target.value }))}
                    />
                    <button
                      className="btn"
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
        <div className="sub-section" style={{ marginTop: 18 }}>
          <div className="sub-section-header">
            <strong className="sub-title">Recent Reconciliation Runs</strong>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Started</th><th>Partial</th><th className="num">Scanned</th><th className="num">Auto</th><th className="num">Escalated</th></tr>
              </thead>
              <tbody>
                {runs.slice(0, 8).map((r) => (
                  <tr key={r.run_id}>
                    <td className="tabular muted">{String(r.started_at || '').slice(11, 19)}</td>
                    <td>
                      <span className={`status-text ${r.partial ? 'st-amber' : 'st-green'}`}>
                        <span className="dot" aria-hidden="true" />
                        {r.partial ? 'PARTIAL' : 'FULL'}
                      </span>
                    </td>
                    <td className="num tabular">{r.scanned}</td>
                    <td className="num tabular">{r.auto_actions}</td>
                    <td className="num tabular">{r.escalated}</td>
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
