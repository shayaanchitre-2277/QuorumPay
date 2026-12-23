import React from 'react';
import { formatINR, shortId } from '../api.js';

const OUTBOX_PILL = {
  PENDING: 'pill-amber',
  DONE: 'pill-green',
  PARKED: 'pill-red',
  CANCELLED: 'pill-muted',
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
        <span className="muted mono" style={{ fontSize: 12 }}>
          Live snapshots from issuer.db, acquirer.db, switch.db
        </span>
      </div>

      <div className="diff-box" style={{ borderColor: netImbalance === 0 ? 'rgba(34,197,94,0.4)' : 'rgba(245,158,11,0.55)' }}>
        <div>
          <div className="diff-stat-label">Issuer CLEARING</div>
          <div className="diff-stat-val mono">{formatINR(issClr)}</div>
        </div>
        <div>
          <div className="diff-stat-label">Acquirer CLEARING</div>
          <div className="diff-stat-val mono">{formatINR(acqClr)}</div>
        </div>
        <div>
          <div className="diff-stat-label">Net Cross-Ledger Imbalance</div>
          <div className="diff-stat-val mono" style={{ color: netImbalance === 0 ? '#4ade80' : '#fbbf24' }}>
            {formatINR(netImbalance)}
          </div>
        </div>
        <div>
          <div className="diff-stat-label">Outbox Queue</div>
          <div style={{ display: 'flex', gap: 6, marginTop: 4, flexWrap: 'wrap' }}>
            <span className="pill pill-amber">PENDING {outboxCounts.PENDING}</span>
            <span className="pill pill-green">DONE {outboxCounts.DONE}</span>
            <span className="pill pill-red">PARKED {outboxCounts.PARKED}</span>
            <span className="pill pill-muted">CANCELLED {outboxCounts.CANCELLED}</span>
          </div>
        </div>
      </div>

      <div className="grid-3">
        <div className="card">
          <div className="card-title-row">
            <strong>issuer.db — Accounts</strong>
            <span className="mono muted" style={{ fontSize: 11 }}>
              Σ={formatINR(issuerSnap?.ledger_sum_paise ?? 0)}
            </span>
          </div>
          <div className="scroll-box" style={{ maxHeight: 220, marginBottom: 10 }}>
            <table>
              <thead><tr><th>Account</th><th className="num">Balance</th><th className="num">Held</th></tr></thead>
              <tbody>
                {issAccts.map((a) => (
                  <tr key={a.account_id}>
                    <td className="mono">{a.account_id}</td>
                    <td className="num mono">{formatINR(a.balance_paise)}</td>
                    <td className="num mono muted">{formatINR(a.held_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <strong style={{ fontSize: 12.5 }}>Recent Ledger Entries (max 80)</strong>
          <div className="scroll-box" style={{ maxHeight: 220, marginTop: 6 }}>
            <table>
              <thead><tr><th>txn</th><th>Account</th><th className="num">Amount</th></tr></thead>
              <tbody>
                {issEntries.map((e) => (
                  <tr key={e.entry_id}>
                    <td className="mono muted">{shortId(e.txn_id)}</td>
                    <td className="mono">{e.account_id}</td>
                    <td className="num mono" style={{ color: e.amount_paise < 0 ? '#fca5a5' : '#86efac' }}>
                      {formatINR(e.amount_paise)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="card">
          <div className="card-title-row">
            <strong>acquirer.db — Accounts</strong>
            <span className="mono muted" style={{ fontSize: 11 }}>
              Σ={formatINR(acquirerSnap?.ledger_sum_paise ?? 0)}
            </span>
          </div>
          <div className="scroll-box" style={{ maxHeight: 220, marginBottom: 10 }}>
            <table>
              <thead><tr><th>Account</th><th className="num">Balance</th><th className="num">Held</th></tr></thead>
              <tbody>
                {acqAccts.map((a) => (
                  <tr key={a.account_id}>
                    <td className="mono">{a.account_id}</td>
                    <td className="num mono">{formatINR(a.balance_paise)}</td>
                    <td className="num mono muted">{formatINR(a.held_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <strong style={{ fontSize: 12.5 }}>Recent Ledger Entries (max 80)</strong>
          <div className="scroll-box" style={{ maxHeight: 220, marginTop: 6 }}>
            <table>
              <thead><tr><th>txn</th><th>Account</th><th className="num">Amount</th></tr></thead>
              <tbody>
                {acqEntries.map((e) => (
                  <tr key={e.entry_id}>
                    <td className="mono muted">{shortId(e.txn_id)}</td>
                    <td className="mono">{e.account_id}</td>
                    <td className="num mono" style={{ color: e.amount_paise < 0 ? '#fca5a5' : '#86efac' }}>
                      {formatINR(e.amount_paise)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="card">
          <div className="card-title-row">
            <strong>switch.db — Outbox Queue</strong>
            <span className="mono muted" style={{ fontSize: 11 }}>recent 80</span>
          </div>
          <div className="scroll-box" style={{ maxHeight: 470 }}>
            <table>
              <thead><tr><th>txn</th><th>Target</th><th>Verb</th><th>Status</th><th className="num">Try</th></tr></thead>
              <tbody>
                {outbox.length === 0 ? (
                  <tr><td colSpan={5} className="muted" style={{ textAlign: 'center', padding: 14 }}>Outbox empty.</td></tr>
                ) : (
                  outbox.map((o) => (
                    <tr key={o.id} title={o.last_error || ''}>
                      <td className="mono muted">{shortId(o.txn_id)}</td>
                      <td className="mono">{o.target}</td>
                      <td className="mono">{o.verb}</td>
                      <td><span className={`pill ${OUTBOX_PILL[o.status] || 'pill-muted'}`}>{o.status}</span></td>
                      <td className="num mono">{o.attempts}</td>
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
