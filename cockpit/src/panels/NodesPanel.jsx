import React, { useState } from 'react';
import { api, formatINR } from '../api.js';

const NODE_META = [
  { key: 'switch', label: 'switch', db: 'switch.db', role: 'Coordinator', supervised: true },
  { key: 'issuer', label: 'issuer', db: 'issuer.db', role: 'Customer Bank', supervised: true },
  { key: 'acquirer', label: 'acquirer', db: 'acquirer.db', role: 'Merchant Bank', supervised: true },
  { key: 'reconciler', label: 'reconciler', db: 'recon.db', role: 'Verifier', supervised: false },
];

export default function NodesPanel({
  nodeHealth,
  supStatus,
  rules,
  invariants,
  onAction,
  notify,
}) {
  const [busyNode, setBusyNode] = useState(null);

  const isPartitioned = (nodeKey) =>
    (rules || []).some(
      (r) =>
        r.action === 'partition' &&
        Array.isArray(r.between) &&
        r.between.map((x) => String(x).toLowerCase()).includes(nodeKey)
    );

  const getBadge = (nodeKey) => {
    const sup = supStatus[nodeKey];
    const h = nodeHealth[nodeKey];
    if (sup && sup.running === false) {
      return { text: 'CRASHED', cls: 'pill-red' };
    }
    if (!h) {
      return { text: 'CRASHED', cls: 'pill-red' };
    }
    if (isPartitioned(nodeKey)) {
      return { text: 'PARTITIONED', cls: 'pill-amber' };
    }
    return { text: 'ONLINE', cls: 'pill-green' };
  };

  const handleKill = async (nodeKey) => {
    setBusyNode(nodeKey);
    try {
      const res = await api.supKill(nodeKey);
      notify(`SIGKILL sent to ${nodeKey} (killed PID ${res.killed_pid ?? 'none'})`, 'ok');
      await onAction();
    } catch (err) {
      notify(`Failed to kill ${nodeKey}: ${err.message}`, 'err');
    } finally {
      setBusyNode(null);
    }
  };

  const handleStart = async (nodeKey) => {
    setBusyNode(nodeKey);
    try {
      const res = await api.supStart(nodeKey);
      notify(`Started ${nodeKey} (PID ${res.pid}, healthy=${res.healthy})`, 'ok');
      await onAction();
    } catch (err) {
      notify(`Failed to start ${nodeKey}: ${err.message}`, 'err');
    } finally {
      setBusyNode(null);
    }
  };

  const invData = invariants?.invariants;
  const chains = invData?.audit_chains || {};

  return (
    <section className="panel">
      <div className="panel-header">
        <h2 className="panel-title">Cluster Nodes &amp; Live Invariants</h2>
        <span className="muted mono" style={{ fontSize: 12 }}>
          1 process = 1 SQLite WAL DB
        </span>
      </div>

      <div className="grid-4">
        {NODE_META.map((meta) => {
          const badge = getBadge(meta.key);
          const sup = supStatus[meta.key];
          const h = nodeHealth[meta.key];
          const pid = sup?.pid ?? h?.pid ?? '—';
          const isRunning = sup ? sup.running : Boolean(h);
          return (
            <div key={meta.key} className="card">
              <div className="card-title-row">
                <div>
                  <strong style={{ fontSize: 15 }}>{meta.label}</strong>
                  <div className="muted" style={{ fontSize: 11.5 }}>{meta.role}</div>
                </div>
                <span className={`pill ${badge.cls}`}>{badge.text}</span>
              </div>
              <div className="mono muted" style={{ fontSize: 12, marginBottom: 10 }}>
                <div>DB: <span style={{ color: '#e6edf7' }}>{meta.db}</span></div>
                <div>PID: <span style={{ color: '#e6edf7' }}>{pid}</span> | Mode: <span style={{ color: '#7dd3fc' }}>{h?.mode ?? '—'}</span></div>
                {sup && sup.last_exit_code !== null && sup.last_exit_code !== undefined && (
                  <div>Last exit: <span style={{ color: '#fca5a5' }}>{sup.last_exit_code}</span></div>
                )}
              </div>
              {meta.supervised ? (
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    className="btn btn-danger btn-sm"
                    disabled={!isRunning || busyNode === meta.key}
                    onClick={() => handleKill(meta.key)}
                  >
                    Kill (SIGKILL)
                  </button>
                  <button
                    className="btn btn-success btn-sm"
                    disabled={isRunning || busyNode === meta.key}
                    onClick={() => handleStart(meta.key)}
                  >
                    Start
                  </button>
                </div>
              ) : (
                <div className="muted" style={{ fontSize: 11.5 }}>
                  Stateless verifier via chaos proxy
                </div>
              )}
            </div>
          );
        })}
      </div>

      <div className="inv-banner">
        <div>
          <strong style={{ fontSize: 12.5, letterSpacing: '0.03em', textTransform: 'uppercase' }}>
            Invariants &amp; Audit Chains:{' '}
          </strong>
          {!invariants ? (
            <span className="pill pill-muted">Loading…</span>
          ) : invariants.partial ? (
            <span className="pill pill-amber">
              PARTIAL ({(invariants.unreachable_nodes || []).join(', ')} down)
            </span>
          ) : invariants.ok ? (
            <span className="pill pill-green">ALL OK</span>
          ) : (
            <span className="pill pill-red">ATTENTION / IMBALANCE</span>
          )}
        </div>

        {invData && (
          <div className="inv-chips">
            <span className={`pill ${invData.I1?.ok ? 'pill-green' : 'pill-red'}`}>
              I1 Sum=0: {invData.I1?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`pill ${invData.I2?.ok ? 'pill-green' : 'pill-red'}`}>
              I2 Balances: {invData.I2?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`pill ${invData.I3?.ok ? 'pill-green' : 'pill-red'}`}>
              I3 Holds≥0: {invData.I3?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`pill ${invData.I4?.ok ? 'pill-green' : 'pill-amber'}`}>
              I4 Clearing Δ: {formatINR(invData.I4?.imbalance)}
            </span>
            <span className={`pill ${invData.I5?.ok ? 'pill-green' : 'pill-red'}`}>
              I5 Effects: {invData.I5?.ok ? 'PASS' : 'FAIL'}
            </span>
            {['switch', 'issuer', 'acquirer'].map((n) => (
              <span
                key={n}
                className={`pill ${chains[n]?.valid ? 'pill-green' : 'pill-red'}`}
                title={chains[n]?.head_hash || ''}
              >
                Chain {n}: {chains[n]?.valid ? `OK (${chains[n]?.count ?? 0})` : 'BROKEN'}
              </span>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
