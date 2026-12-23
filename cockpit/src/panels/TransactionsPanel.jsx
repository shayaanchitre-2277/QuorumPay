import React, { useState } from 'react';
import { api, formatINR, makeUuid, shortId } from '../api.js';

const STATE_PILL = {
  INITIATED: 'pill-muted',
  PENDING: 'pill-amber',
  CONFIRMED: 'pill-green',
  FAILED: 'pill-red',
  REVERSED: 'pill-purple',
};

const CUSTOMERS = Array.from({ length: 20 }, (_, i) => `cust-${String(i + 1).padStart(2, '0')}`);
const MERCHANTS = Array.from({ length: 5 }, (_, i) => `merch-${String(i + 1).padStart(2, '0')}`);

export default function TransactionsPanel({ transactions, onRefresh, notify }) {
  const [role, setRole] = useState('operator');
  const [selectedCustomer, setSelectedCustomer] = useState('cust-01');
  const [selectedMerchant, setSelectedMerchant] = useState('merch-01');
  const [busyTxn, setBusyTxn] = useState(null);

  const filtered = [...(transactions || [])]
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
    .filter((t) => {
      if (role === 'customer') {
        return t.debit_account === selectedCustomer || t.credit_account === selectedCustomer;
      }
      if (role === 'merchant') {
        return t.credit_account === selectedMerchant || t.debit_account === selectedMerchant;
      }
      return true;
    });

  const handleReverse = async (txnId) => {
    setBusyTxn(txnId);
    try {
      const rev = await api.reversePayment(txnId, `rev-${makeUuid()}`);
      notify(`Initiated compensating REVERSAL ${rev.txn_id.slice(0, 8)}… for ${txnId.slice(0, 8)}…`, 'ok');
      await onRefresh();
    } catch (err) {
      notify(`Reversal rejected: ${err.message}`, 'err');
    } finally {
      setBusyTxn(null);
    }
  };

  return (
    <section className="panel">
      <div className="panel-header">
        <h2 className="panel-title">Transactions ({filtered.length})</h2>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <label className="muted" style={{ fontSize: 12 }}>Role Filter:</label>
          <select className="select" value={role} onChange={(e) => setRole(e.target.value)}>
            <option value="operator">Operator View (All)</option>
            <option value="customer">Customer View</option>
            <option value="merchant">Merchant View</option>
          </select>
          {role === 'customer' && (
            <select
              className="select mono"
              value={selectedCustomer}
              onChange={(e) => setSelectedCustomer(e.target.value)}
            >
              {CUSTOMERS.map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          )}
          {role === 'merchant' && (
            <select
              className="select mono"
              value={selectedMerchant}
              onChange={(e) => setSelectedMerchant(e.target.value)}
            >
              {MERCHANTS.map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
          )}
        </div>
      </div>

      <div className="table-wrap scroll-box" style={{ maxHeight: 480 }}>
        <table>
          <thead>
            <tr>
              <th>txn_id</th>
              <th>client_ref</th>
              <th>Kind</th>
              <th>Debit → Credit</th>
              <th className="num">Amount</th>
              <th>State</th>
              <th>Settled</th>
              {role === 'operator' && <th>Decision</th>}
              {role === 'operator' && <th>Acks (D/C)</th>}
              <th>Review</th>
              {role === 'operator' && <th>Action</th>}
            </tr>
          </thead>
          <tbody>
            {filtered.length === 0 ? (
              <tr>
                <td colSpan={role === 'operator' ? 11 : 8} className="muted" style={{ textAlign: 'center', padding: 18 }}>
                  No transactions match the current filter.
                </td>
              </tr>
            ) : (
              filtered.map((t) => {
                const isSettled = t.state === 'CONFIRMED';
                return (
                  <tr key={t.txn_id}>
                    <td className="mono" title={t.txn_id}>{shortId(t.txn_id)}</td>
                    <td className="mono muted">{t.client_ref || '—'}</td>
                    <td><span className={`pill ${t.kind === 'REVERSAL' ? 'pill-purple' : 'pill-muted'}`}>{t.kind}</span></td>
                    <td className="mono">{t.debit_account} → {t.credit_account}</td>
                    <td className="num mono">{formatINR(t.amount_paise)}</td>
                    <td><span className={`pill ${STATE_PILL[t.state] || 'pill-muted'}`}>{t.state}</span></td>
                    <td>
                      <span className={`pill ${isSettled ? 'pill-green' : 'pill-muted'}`}>
                        {isSettled ? 'SETTLED' : (t.state === 'PENDING' ? 'PENDING' : 'NO')}
                      </span>
                    </td>
                    {role === 'operator' && (
                      <td className="mono">{t.decision || '—'}</td>
                    )}
                    {role === 'operator' && (
                      <td className="mono">{t.debit_ack ?? 0} / {t.credit_ack ?? 0}</td>
                    )}
                    <td>
                      {t.review_status && t.review_status !== 'NONE' ? (
                        <span className={`pill ${t.review_status === 'ACKNOWLEDGED' ? 'pill-green' : 'pill-red'}`}>
                          {t.review_status}
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    {role === 'operator' && (
                      <td>
                        {t.state === 'CONFIRMED' && t.kind === 'PAYMENT' ? (
                          <button
                            className="btn btn-sm"
                            disabled={busyTxn === t.txn_id}
                            onClick={() => handleReverse(t.txn_id)}
                          >
                            {busyTxn === t.txn_id ? '…' : 'Reverse'}
                          </button>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                    )}
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
