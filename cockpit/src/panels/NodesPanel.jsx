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
      return { text: 'CRASHED', cls: 'st-red' };
    }
    if (!h) {
      return { text: 'CRASHED', cls: 'st-red' };
    }
    if (isPartitioned(nodeKey)) {
      return { text: 'PARTITIONED', cls: 'st-amber' };
    }
    return { text: 'ONLINE', cls: 'st-green' };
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
        <span className="meta-note tabular">
          1 process = 1 SQLite WAL DB
        </span>
      </div>

      <div className="nodes-strip">
        {NODE_META.map((meta) => {
          const badge = getBadge(meta.key);
          const sup = supStatus[meta.key];
          const h = nodeHealth[meta.key];
          const pid = sup?.pid ?? h?.pid ?? '—';
          const isRunning = sup ? sup.running : Boolean(h);
          return (
            <div key={meta.key} className="node-cell">
              <div className="node-cell-top">
                <div>
                  <div className="node-name">{meta.label}</div>
                  <div className="node-role">{meta.role}</div>
                </div>
                <span className={`status-text ${badge.cls}`}>
                  <span className="dot" aria-hidden="true" />
                  {badge.text}
                </span>
              </div>
              <div className="node-meta">
                <div>DB: <span className="mono node-val">{meta.db}</span></div>
                <div className="tabular">
                  PID: <span className="mono node-val">{pid}</span> | Mode: <span className="node-val">{h?.mode ?? '—'}</span>
                </div>
                {sup && sup.last_exit_code !== null && sup.last_exit_code !== undefined && (
                  <div className="tabular">
                    Last exit: <span className="text-red">{sup.last_exit_code}</span>
                  </div>
                )}
              </div>
              {meta.supervised ? (
                <div className="node-actions">
                  <button
                    className="btn btn-danger"
                    disabled={!isRunning || busyNode === meta.key}
                    onClick={() => handleKill(meta.key)}
                  >
                    Kill (SIGKILL)
                  </button>
                  <button
                    className="btn"
                    disabled={isRunning || busyNode === meta.key}
                    onClick={() => handleStart(meta.key)}
                  >
                    Start
                  </button>
                </div>
              ) : (
                <div className="muted text-sm">
                  Stateless verifier via chaos proxy
                </div>
              )}
            </div>
          );
        })}
      </div>

      <div className="inv-banner">
        <div>
          <span className="inv-label">Invariants &amp; Audit Chains: </span>
          {!invariants ? (
            <span className="muted text-sm">Loading…</span>
          ) : invariants.partial ? (
            <span className="inv-overall-warn">
              PARTIAL ({(invariants.unreachable_nodes || []).join(', ')} down)
            </span>
          ) : invariants.ok ? (
            <span className="inv-overall-ok">ALL OK</span>
          ) : (
            <span className="inv-overall-fail">ATTENTION / IMBALANCE</span>
          )}
        </div>

        {invData && (
          <div className="inv-chips">
            <span className={`inv-item ${invData.I1?.ok ? 'inv-item-pass' : 'inv-item-fail'}`}>
              {invData.I1?.ok && <span className="dot inv-mark" aria-hidden="true" />}
              I1 Sum=0: {invData.I1?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`inv-item ${invData.I2?.ok ? 'inv-item-pass' : 'inv-item-fail'}`}>
              {invData.I2?.ok && <span className="dot inv-mark" aria-hidden="true" />}
              I2 Balances: {invData.I2?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`inv-item ${invData.I3?.ok ? 'inv-item-pass' : 'inv-item-fail'}`}>
              {invData.I3?.ok && <span className="dot inv-mark" aria-hidden="true" />}
              I3 Holds≥0: {invData.I3?.ok ? 'PASS' : 'FAIL'}
            </span>
            <span className={`inv-item ${invData.I4?.ok ? 'inv-item-pass' : 'inv-item-fail'}`}>
              {invData.I4?.ok && <span className="dot inv-mark" aria-hidden="true" />}
              I4 Clearing Δ: {formatINR(invData.I4?.imbalance)}
            </span>
            <span className={`inv-item ${invData.I5?.ok ? 'inv-item-pass' : 'inv-item-fail'}`}>
              {invData.I5?.ok && <span className="dot inv-mark" aria-hidden="true" />}
              I5 Effects: {invData.I5?.ok ? 'PASS' : 'FAIL'}
            </span>
            {['switch', 'issuer', 'acquirer'].map((n) => (
              <span
                key={n}
                className={`inv-item ${chains[n]?.valid ? 'inv-item-pass' : 'inv-item-fail'}`}
                title={chains[n]?.head_hash || ''}
              >
                {chains[n]?.valid && <span className="dot inv-mark" aria-hidden="true" />}
                Chain {n}: {chains[n]?.valid ? `OK (${chains[n]?.count ?? 0})` : 'BROKEN'}
              </span>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
