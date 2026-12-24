import React, { useState } from 'react';
import {
  api,
  defaultAcquirerSeed,
  defaultIssuerSeed,
  makeUuid,
} from '../api.js';

export default function ChaosPanel({ rules, events, onRefresh, notify }) {
  const [busy, setBusy] = useState(null);
  const [lastPayment, setLastPayment] = useState(null);

  const run = async (key, fn) => {
    setBusy(key);
    try {
      await fn();
      await onRefresh();
    } catch (err) {
      notify(`Action failed: ${err.message}`, 'err');
    } finally {
      setBusy(null);
    }
  };

  const makePayload = (custIdx, merchIdx, amountPaise, ref) => ({
    debit_node: 'issuer',
    debit_account: `cust-${String(custIdx).padStart(2, '0')}`,
    credit_node: 'acquirer',
    credit_account: `merch-${String(merchIdx).padStart(2, '0')}`,
    amount_paise: amountPaise,
    client_id: 'cockpit-demo',
    client_ref: ref,
  });

  const handleSeedFresh = () =>
    run('seed', async () => {
      await api.clearRules();
      await api.clearSchedule();
      await api.clearEvents();
      await api.supStart('switch').catch(() => {});
      await api.supStart('issuer').catch(() => {});
      await api.supStart('acquirer').catch(() => {});
      await api.resetNode('switch', 'resilient');
      await api.resetNode('issuer', 'resilient');
      await api.resetNode('acquirer', 'resilient');
      await api.resetRecon();
      await api.seedBank('issuer', defaultIssuerSeed());
      await api.seedBank('acquirer', defaultAcquirerSeed());
      setLastPayment(null);
      notify('Reset all nodes to resilient mode and seeded 20 customers + 5 merchants + CLEARING.', 'ok');
    });

  const handleConcurrentLoad = () =>
    run('load', async () => {
      const batchTag = makeUuid().slice(0, 6);
      let last = null;
      const promises = Array.from({ length: 25 }, (_, i) => {
        const ref = `demo-load-${batchTag}-${String(i + 1).padStart(2, '0')}`;
        const payload = makePayload((i % 20) + 1, (i % 5) + 1, 10_000 + (i % 5) * 5_000, ref);
        return api.sendPayment(payload, ref).then((r) => {
          last = { payload, idemKey: ref, txnId: r.txn_id };
          return r;
        });
      });
      await Promise.all(promises);
      if (last) setLastPayment(last);
      notify('Submitted 25 concurrent payments to switch (POST /payments → 202).', 'ok');
    });

  const handleDelayAck = () =>
    run('delay', async () => {
      await api.addRule({
        action: 'delay_response',
        source: 'switch',
        target: 'acquirer',
        verb: 'commit',
        ms: 5000,
        count: 1,
      });
      const ref = `demo-delay-${makeUuid().slice(0, 6)}`;
      const payload = makePayload(1, 1, 12_500, ref);
      const res = await api.sendPayment(payload, ref);
      setLastPayment({ payload, idemKey: ref, txnId: res.txn_id });
      notify(`Added 5s delay on acquirer commit & sent ${res.txn_id.slice(0, 8)}… Watch PENDING → CONFIRMED.`, 'ok');
    });

  const handleReplayLast = () =>
    run('replay', async () => {
      let target = lastPayment;
      if (!target) {
        const ref = `demo-pay-${makeUuid().slice(0, 6)}`;
        const payload = makePayload(2, 2, 15_000, ref);
        const res = await api.sendPayment(payload, ref);
        target = { payload, idemKey: ref, txnId: res.txn_id };
        setLastPayment(target);
      }
      const replies = await Promise.all(
        Array.from({ length: 5 }, () => api.sendPayment(target.payload, target.idemKey))
      );
      const ids = new Set(replies.map((r) => r.txn_id));
      notify(`Replayed 5x with same Idempotency-Key → ${ids.size} unique txn_id (${target.txnId.slice(0, 8)}…).`, 'ok');
    });

  const handlePartition = () =>
    run('part', async () => {
      await api.addRule({
        action: 'partition',
        between: ['switch', 'acquirer'],
        ttl_s: 25,
      });
      const tag = makeUuid().slice(0, 6);
      for (let i = 0; i < 3; i += 1) {
        const ref = `demo-part-${tag}-${i + 1}`;
        const payload = makePayload(3 + i, 1, 20_000, ref);
        await api.sendPayment(payload, ref);
      }
      notify('Partitioned switch ↔ acquirer (25s TTL) & sent 3 payments. None will falsely confirm.', 'ok');
    });

  const handleHeal = () =>
    run('heal', async () => {
      await api.clearRules();
      await api.clearSchedule();
      notify('Cleared all active chaos rules and schedules.', 'ok');
    });

  const handleCrashDebit = () =>
    run('crash', async () => {
      await api.clearRules();
      await api.armCrash('issuer', 'after_commit_before_reply');
      const ref = `demo-s5-${makeUuid().slice(0, 6)}`;
      const payload = makePayload(4, 3, 18_000, ref);
      const res = await api.sendPayment(payload, ref);
      setLastPayment({ payload, idemKey: ref, txnId: res.txn_id });
      notify(`Armed S5 crash on issuer & sent ${res.txn_id.slice(0, 8)}… Issuer will exit(137) right after debit commit.`, 'ok');
    });

  const handleRestartIssuer = () =>
    run('restart-iss', async () => {
      const res = await api.supStart('issuer');
      notify(`Restarted issuer (new PID ${res.pid}, healthy=${res.healthy}). Outbox will converge.`, 'ok');
    });

  const handleReconcile = () =>
    run('recon', async () => {
      const res = await api.runReconcile(0);
      notify(
        `Reconcile ${res.partial ? 'PARTIAL' : 'COMPLETE'}: scanned=${res.scanned}, auto_actions=${res.auto_actions}, escalated=${res.escalated}, passes=${res.passes}.`,
        res.partial ? 'err' : 'ok'
      );
    });

  const handleSplitOutcome = () =>
    run('s6', async () => {
      await api.clearRules();
      await api.supStart('issuer').catch(() => {});
      await api.supStart('acquirer').catch(() => {});
      const rule = await api.addRule({
        action: 'drop_request',
        source: 'switch',
        target: 'issuer',
        verb: 'commit',
      });
      const ref = `demo-s6-${makeUuid().slice(0, 6)}`;
      const payload = makePayload(5, 4, 25_000, ref);
      const res = await api.sendPayment(payload, ref);
      const txnId = res.txn_id;
      setLastPayment({ payload, idemKey: ref, txnId });

      // Wait for acquirer COMMITTED and issuer PREPARED
      const deadline = Date.now() + 12_000;
      let ready = false;
      while (Date.now() < deadline) {
        const [issSnap, acqSnap] = await Promise.all([
          api.bankSnapshot('issuer'),
          api.bankSnapshot('acquirer'),
        ]);
        const iOp = (issSnap.ops || []).find((o) => o.txn_id === txnId);
        const aOp = (acqSnap.ops || []).find((o) => o.txn_id === txnId);
        if (iOp?.status === 'PREPARED' && aOp?.status === 'COMMITTED') {
          ready = true;
          break;
        }
        await new Promise((r) => setTimeout(r, 200));
      }
      if (!ready) {
        await api.clearRules();
        throw new Error('Timed out waiting for acquirer COMMITTED + issuer PREPARED');
      }
      await api.forceAbort('issuer', txnId);
      await api.clearRules();
      const rec = await api.runReconcile(0);
      notify(
        `S6 triggered on ${txnId.slice(0, 8)}… (rule ${rule.id} cleared). Reconciler escalated=${rec.escalated} → check Review Queue.`,
        'ok'
      );
    });

  return (
    <section className="panel">
      <div className="panel-header">
        <h2 className="panel-title">5-Minute Judge Demo Controls (SIMULATION ONLY)</h2>
        <span className="status-text st-amber">
          <span className="dot" aria-hidden="true" />
          Fault Proxy: chaos:8100
        </span>
      </div>

      <div className="action-grid">
        <div className="action-card">
          <div>
            <strong>1. Seed Fresh Data</strong>
            <small>Wipe all DBs to resilient mode, clear chaos, seed 20 customers + 5 merchants + CLEARING.</small>
          </div>
          <button className="btn" disabled={busy !== null} onClick={handleSeedFresh}>
            {busy === 'seed' ? 'Seeding…' : 'Seed Fresh Data'}
          </button>
        </div>

        <div className="action-card">
          <div>
            <strong>2. Run Concurrent Load</strong>
            <small>Fire 25 simultaneous payments across seeded customers &amp; merchants.</small>
          </div>
          <button className="btn" disabled={busy !== null} onClick={handleConcurrentLoad}>
            {busy === 'load' ? 'Sending…' : 'Run Concurrent Load (25 txns)'}
          </button>
        </div>

        <div className="action-card">
          <div>
            <strong>3. Delay Ack 5s (S3)</strong>
            <small>Add 5000ms delay on acquirer commit (2s timeout) + send payment.</small>
          </div>
          <button className="btn" disabled={busy !== null} onClick={handleDelayAck}>
            {busy === 'delay' ? 'Sending…' : 'Delay Ack 5s + Send Payment'}
          </button>
        </div>

        <div className="action-card">
          <div>
            <strong>4. Replay Storm (S2)</strong>
            <small>Resend last payment’s exact Idempotency-Key 5x simultaneously.</small>
          </div>
          <button className="btn" disabled={busy !== null} onClick={handleReplayLast}>
            {busy === 'replay' ? 'Replaying…' : 'Replay Last Payment (5x)'}
          </button>
        </div>

        <div className="action-card">
          <div>
            <strong>5. Partition Merchant Bank (S4)</strong>
            <small>Cut switch ↔ acquirer for 25s &amp; submit 3 payments, or heal immediately.</small>
          </div>
          <div className="btn-row">
            <button className="btn btn-danger" disabled={busy !== null} onClick={handlePartition}>
              Partition (25s)
            </button>
            <button className="btn" disabled={busy !== null} onClick={handleHeal}>
              Heal All Faults
            </button>
          </div>
        </div>

        <div className="action-card">
          <div>
            <strong>6. Crash After Debit (S5)</strong>
            <small>Arm os._exit(137) on issuer right after debit commit, then restart.</small>
          </div>
          <div className="btn-row">
            <button className="btn btn-danger" disabled={busy !== null} onClick={handleCrashDebit}>
              Arm Crash &amp; Send
            </button>
            <button className="btn" disabled={busy !== null} onClick={handleRestartIssuer}>
              Restart Issuer
            </button>
          </div>
        </div>

        <div className="action-card">
          <div>
            <strong>7. Run Reconciliation</strong>
            <small>Bank-first snapshots → auto-repair parked outbox &amp; confirm 2-scan escalations.</small>
          </div>
          <button className="btn btn-accent" disabled={busy !== null} onClick={handleReconcile}>
            {busy === 'recon' ? 'Running…' : 'Run Reconciliation'}
          </button>
        </div>

        <div className="action-card">
          <div>
            <strong>8. Split Outcome (S6)</strong>
            <small>Block issuer commit, force-abort hold, reconcile → flags Review Queue honestly.</small>
          </div>
          <button className="btn btn-danger" disabled={busy !== null} onClick={handleSplitOutcome}>
            {busy === 's6' ? 'Triggering…' : 'Trigger Split Outcome (S6)'}
          </button>
        </div>
      </div>

      <div className="grid-2">
        <div className="sub-section">
          <div className="sub-section-header">
            <strong className="sub-title">Active Chaos Rules ({rules.length})</strong>
            <button className="btn" onClick={handleHeal}>Clear</button>
          </div>
          {rules.length === 0 ? (
            <div className="muted text-sm">No active fault rules (transparent pass-through).</div>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr><th>ID</th><th>Action</th><th>Match</th><th>Remaining</th><th className="num">Hits</th></tr>
                </thead>
                <tbody>
                  {rules.map((r) => (
                    <tr key={r.id}>
                      <td className="mono">{r.id}</td>
                      <td>
                        <span className="status-text st-red">
                          <span className="dot" aria-hidden="true" />
                          {r.action}
                        </span>
                      </td>
                      <td className="mono text-sm">
                        {r.between ? r.between.join(' ↔ ') : `${r.source || '*'} → ${r.target || '*'} (${r.verb})`}
                        {r.ms ? ` ${r.ms}ms` : ''}
                        {r.times ? ` ${r.times}x` : ''}
                      </td>
                      <td className="tabular text-sm">
                        {r.count !== null && r.count !== undefined ? `${r.count} hits` : ''}
                        {r.remaining_ttl_s !== null && r.remaining_ttl_s !== undefined ? ` ${r.remaining_ttl_s}s` : ''}
                      </td>
                      <td className="num tabular">{r.hits}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="sub-section">
          <div className="sub-section-header">
            <strong className="sub-title">Fault Event Ring Buffer ({events.length})</strong>
            <button
              className="btn"
              onClick={async () => {
                await api.clearEvents();
                await onRefresh();
              }}
            >
              Clear
            </button>
          </div>
          <div className="scroll-box">
            {events.length === 0 ? (
              <div className="muted text-sm">No faults injected yet.</div>
            ) : (
              <div className="table-wrap">
                <table className="text-sm">
                  <thead>
                    <tr><th>Time</th><th>Action</th><th>Route</th><th>Verb</th><th>Ref</th></tr>
                  </thead>
                  <tbody>
                    {[...events].reverse().slice(0, 40).map((e, idx) => (
                      <tr key={`${e.ts}-${idx}`}>
                        <td className="tabular muted">{String(e.ts).slice(11, 19)}</td>
                        <td>
                          <span className="status-text st-amber">
                            <span className="dot" aria-hidden="true" />
                            {e.action}
                          </span>
                        </td>
                        <td>{e.source} → {e.target}</td>
                        <td>{e.verb}</td>
                        <td className="mono muted">{e.client_ref || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
