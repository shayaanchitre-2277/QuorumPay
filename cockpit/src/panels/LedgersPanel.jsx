import React from 'react';
import { formatINR, shortId } from '../api.js';

const OUTBOX_CLS = {
  PENDING: 'st-amber',
  DONE: 'st-green',
  PARKED: 'st-red',
  CANCELLED: 'st-muted',
};

export default function LedgersPanel({ issuerSnap, acquirerSnap, switchSnap }) {
  const issAccts = issuerSnap?.accounts || [];
  const acqAccts = acquirerSnap?.accounts || [];
  const issEntries = [...(issuerSnap?.ledger_entries || [])].reverse().slice(0, 80);
  const acqEntries = [...(acquirerSnap?.ledger_entries || [])].reverse().slice(0, 80);
  const outbox = [...(switchSnap?.outbox || [])].reverse().slice(0, 80);

  const issClr = issAccts.find((a) => a.account_id === 'CLEARING')?.balance_paise ?? 0;
  const acqClr = acqAccts.find((a) => a.account_id === 'CLEARING')?.balance_paise ?? 0;
  const netImbalance = issClr + acqClr;

  const outboxCounts = (switchSnap?.outbox || []).reduce(
    (acc, o) => {
      acc[o.status] = (acc[o.status] || 0) + 1;
      return acc;
    },
    { PENDING: 0, DONE: 0, PARKED: 0, CANCELLED: 0 }
  );

  return (
    <section className="panel">
      <div className="panel-header">
        <h2 className="panel-title">Raw Ledgers, Outbox &amp; Cross-Ledger Diff</h2>
        <span className="meta-note">
          Live snapshots from <span className="mono">issuer.db</span>, <span className="mono">acquirer.db</span>, <span className="mono">switch.db</span>
        </span>
      </div>

      <div className={`diff-box ${netImbalance !== 0 ? 'diff-box-warn' : ''}`}>
        <div>
          <div className="diff-stat-label">Issuer CLEARING</div>
          <div className="diff-stat-val tabular">{formatINR(issClr)}</div>
        </div>
        <div>
          <div className="diff-stat-label">Acquirer CLEARING</div>
          <div className="diff-stat-val tabular">{formatINR(acqClr)}</div>
        </div>
        <div>
          <div className="diff-stat-label">Net Cross-Ledger Imbalance</div>
          <div className={`diff-stat-val tabular ${netImbalance === 0 ? 'text-green' : 'text-red'}`}>
            {formatINR(netImbalance)}
          </div>
        </div>
        <div>
          <div className="diff-stat-label">Outbox Queue</div>
          <div className="outbox-summary tabular">
            <span className="status-text st-amber"><span className="dot" aria-hidden="true" />PENDING {outboxCounts.PENDING}</span>
            <span className="status-text st-green"><span className="dot" aria-hidden="true" />DONE {outboxCounts.DONE}</span>
            <span className="status-text st-red"><span className="dot" aria-hidden="true" />PARKED {outboxCounts.PARKED}</span>
            <span className="status-text st-muted"><span className="dot" aria-hidden="true" />CANCELLED {outboxCounts.CANCELLED}</span>
          </div>
        </div>
      </div>

      <div className="grid-3">
        <div className="sub-section">
          <div className="sub-section-header">
            <strong className="sub-title"><span className="mono">issuer.db</span> — Accounts</strong>
            <span className="tabular muted text-sm">
              Σ={formatINR(issuerSnap?.ledger_sum_paise ?? 0)}
            </span>
          </div>
          <div className="table-wrap scroll-box" style={{ maxHeight: 220, marginBottom: 14 }}>
            <table>
              <thead><tr><th>Account</th><th className="num">Balance</th><th className="num">Held</th></tr></thead>
              <tbody>
                {issAccts.map((a) => (
                  <tr key={a.account_id}>
                    <td className="mono">{a.account_id}</td>
                    <td className="num tabular">{formatINR(a.balance_paise)}</td>
                    <td className="num tabular muted">{formatINR(a.held_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="sub-title" style={{ marginBottom: 6 }}>Recent Ledger Entries (max 80)</div>
          <div className="table-wrap scroll-box" style={{ maxHeight: 220 }}>
            <table>
              <thead><tr><th>txn</th><th>Account</th><th className="num">Amount</th></tr></thead>
              <tbody>
                {issEntries.map((e) => (
                  <tr key={e.entry_id}>
                    <td className="mono muted">{shortId(e.txn_id)}</td>
                    <td className="mono">{e.account_id}</td>
                    <td className={`num tabular ${e.amount_paise < 0 ? 'text-red' : 'text-green'}`}>
                      {formatINR(e.amount_paise)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="sub-section">
          <div className="sub-section-header">
            <strong className="sub-title"><span className="mono">acquirer.db</span> — Accounts</strong>
            <span className="tabular muted text-sm">
              Σ={formatINR(acquirerSnap?.ledger_sum_paise ?? 0)}
            </span>
          </div>
          <div className="table-wrap scroll-box" style={{ maxHeight: 220, marginBottom: 14 }}>
            <table>
              <thead><tr><th>Account</th><th className="num">Balance</th><th className="num">Held</th></tr></thead>
              <tbody>
                {acqAccts.map((a) => (
                  <tr key={a.account_id}>
                    <td className="mono">{a.account_id}</td>
                    <td className="num tabular">{formatINR(a.balance_paise)}</td>
                    <td className="num tabular muted">{formatINR(a.held_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="sub-title" style={{ marginBottom: 6 }}>Recent Ledger Entries (max 80)</div>
          <div className="table-wrap scroll-box" style={{ maxHeight: 220 }}>
            <table>
              <thead><tr><th>txn</th><th>Account</th><th className="num">Amount</th></tr></thead>
              <tbody>
                {acqEntries.map((e) => (
                  <tr key={e.entry_id}>
                    <td className="mono muted">{shortId(e.txn_id)}</td>
                    <td className="mono">{e.account_id}</td>
                    <td className={`num tabular ${e.amount_paise < 0 ? 'text-red' : 'text-green'}`}>
                      {formatINR(e.amount_paise)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="sub-section">
          <div className="sub-section-header">
            <strong className="sub-title"><span className="mono">switch.db</span> — Outbox Queue</strong>
            <span className="muted text-sm">recent 80</span>
          </div>
          <div className="table-wrap scroll-box" style={{ maxHeight: 480 }}>
            <table>
              <thead><tr><th>txn</th><th>Target</th><th>Verb</th><th>Status</th><th className="num">Try</th></tr></thead>
              <tbody>
                {outbox.length === 0 ? (
                  <tr><td colSpan={5} className="empty-cell">Outbox empty.</td></tr>
                ) : (
                  outbox.map((o) => (
                    <tr
                      key={o.id}
                      title={o.last_error || ''}
                      className={o.status === 'PENDING' ? 'row-pending' : o.status === 'PARKED' ? 'row-review' : ''}
                    >
                      <td className="mono muted">{shortId(o.txn_id)}</td>
                      <td>{o.target}</td>
                      <td>{o.verb}</td>
                      <td>
                        <span className={`status-text ${OUTBOX_CLS[o.status] || 'st-muted'}`}>
                          <span className="dot" aria-hidden="true" />
                          {o.status}
                        </span>
                      </td>
                      <td className="num tabular">{o.attempts}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>
  );
}
