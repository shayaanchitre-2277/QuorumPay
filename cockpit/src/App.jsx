import React, { useCallback, useEffect, useState } from 'react';
import { api } from './api.js';
import NodesPanel from './panels/NodesPanel.jsx';
import ChaosPanel from './panels/ChaosPanel.jsx';
import TransactionsPanel from './panels/TransactionsPanel.jsx';
import LedgersPanel from './panels/LedgersPanel.jsx';
import ReviewPanel from './panels/ReviewPanel.jsx';
import MetricsPanel from './panels/MetricsPanel.jsx';

const TABS = [
  { id: 'demo', label: 'Demo & Transactions' },
  { id: 'ledgers', label: 'Raw Ledgers & Diff' },
  { id: 'review', label: 'Review Queue' },
  { id: 'metrics', label: 'Benchmarks' },
];

export default function App() {
  const [tab, setTab] = useState('demo');
  const [polling, setPolling] = useState(true);
  const [toast, setToast] = useState(null);
  const [lastUpdated, setLastUpdated] = useState(null);

  const [nodeHealth, setNodeHealth] = useState({});
  const [supStatus, setSupStatus] = useState({});
  const [rules, setRules] = useState([]);
  const [events, setEvents] = useState([]);
  const [switchSnap, setSwitchSnap] = useState(null);
  const [issuerSnap, setIssuerSnap] = useState(null);
  const [acquirerSnap, setAcquirerSnap] = useState(null);
  const [discrepancies, setDiscrepancies] = useState([]);
  const [runs, setRuns] = useState([]);
  const [invariants, setInvariants] = useState(null);

  const notify = useCallback((message, kind = 'info') => {
    setToast({ message, kind, ts: Date.now() });
  }, []);

  const refresh = useCallback(async () => {
    const safe = (p) => p.catch(() => null);
    const [
      hSw, hIss, hAcq, hRec,
      sSw, sIss, sAcq,
      rData, eData,
      swS, issS, acqS,
      discData, runsData, invData,
    ] = await Promise.all([
      safe(api.health('switch')),
      safe(api.health('issuer')),
      safe(api.health('acquirer')),
      safe(api.health('reconciler')),
      safe(api.supStatus('switch')),
      safe(api.supStatus('issuer')),
      safe(api.supStatus('acquirer')),
      safe(api.getRules()),
      safe(api.getEvents(60)),
      safe(api.switchSnapshot()),
      safe(api.bankSnapshot('issuer')),
      safe(api.bankSnapshot('acquirer')),
      safe(api.getDiscrepancies()),
      safe(api.getRuns()),
      safe(api.getInvariants()),
    ]);

    setNodeHealth({ switch: hSw, issuer: hIss, acquirer: hAcq, reconciler: hRec });
    setSupStatus({ switch: sSw, issuer: sIss, acquirer: sAcq });
    if (rData?.rules) setRules(rData.rules);
    if (eData?.events) setEvents(eData.events);
    if (swS) setSwitchSnap(swS);
    if (issS) setIssuerSnap(issS);
    if (acqS) setAcquirerSnap(acqS);
    if (Array.isArray(discData)) setDiscrepancies(discData);
    if (Array.isArray(runsData)) setRuns(runsData);
    if (invData) setInvariants(invData);
    setLastUpdated(new Date().toLocaleTimeString());
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    if (!polling) return undefined;
    const id = setInterval(refresh, 1500);
    return () => clearInterval(id);
  }, [polling, refresh]);

  const unresolvedCount = discrepancies.filter(
    (d) => d.status === 'UNRESOLVED_MANUAL_REVIEW'
  ).length;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div>
          <h1 className="brand-title">
            QuorumPay
            <span className="sim-badge">SIMULATION ONLY — FICTIONAL ACCOUNTS &amp; PAISE</span>
          </h1>
          <p className="brand-sub">
            Fault-Tolerant Distributed Payment Reconciliation System · INVENTRA 2026 (PS-02)
          </p>
        </div>
        <div className="topbar-controls">
          <span className="mono muted" style={{ fontSize: 11.5 }}>
            {lastUpdated ? `Updated ${lastUpdated}` : 'Loading…'}
          </span>
          <button className="btn" onClick={() => setPolling((p) => !p)}>
            {polling ? 'Pause Polling' : 'Resume Polling'}
          </button>
          <button className="btn btn-primary" onClick={refresh}>
            Refresh
          </button>
        </div>
      </header>

      {toast && (
        <div className={`toast ${toast.kind === 'err' ? 'toast-err' : toast.kind === 'ok' ? 'toast-ok' : ''}`}>
          <span>{toast.message}</span>
          <button className="btn btn-sm" onClick={() => setToast(null)}>Dismiss</button>
        </div>
      )}

      <NodesPanel
        nodeHealth={nodeHealth}
        supStatus={supStatus}
        rules={rules}
        invariants={invariants}
        onAction={refresh}
        notify={notify}
      />

      <nav className="nav-tabs">
        {TABS.map((t) => (
          <button
            key={t.id}
            className={`tab-btn ${tab === t.id ? 'active' : ''}`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
            {t.id === 'review' && unresolvedCount > 0 && (
              <span className="pill pill-red">{unresolvedCount}</span>
            )}
          </button>
        ))}
      </nav>

      {tab === 'demo' && (
        <>
          <ChaosPanel rules={rules} events={events} onRefresh={refresh} notify={notify} />
          <TransactionsPanel
            transactions={switchSnap?.transactions || []}
            onRefresh={refresh}
            notify={notify}
          />
        </>
      )}

      {tab === 'ledgers' && (
        <LedgersPanel
          issuerSnap={issuerSnap}
          acquirerSnap={acquirerSnap}
          switchSnap={switchSnap}
        />
      )}

      {tab === 'review' && (
        <ReviewPanel
          discrepancies={discrepancies}
          runs={runs}
          onRefresh={refresh}
          notify={notify}
        />
      )}

      {tab === 'metrics' && <MetricsPanel />}
    </div>
  );
}
