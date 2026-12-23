// All calls use relative paths served by chaos:8100 (zero CORS errors).

async function request(url, options = {}) {
  const res = await fetch(url, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    const err = new Error(
      (data && (data.detail?.message || data.detail || data.error)) || `HTTP ${res.status}`
    );
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function formatINR(paise) {
  if (paise === null || paise === undefined || Number.isNaN(Number(paise))) return '—';
  const num = Number(paise) / 100;
  const sign = num < 0 ? '-' : '';
  return `${sign}₹${Math.abs(num).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function shortId(id) {
  if (!id) return '—';
  const s = String(id);
  return s.length > 10 ? `${s.slice(0, 8)}…` : s;
}

export function defaultIssuerSeed() {
  const accounts = [];
  for (let i = 1; i <= 20; i += 1) {
    accounts.push({
      account_id: `cust-${String(i).padStart(2, '0')}`,
      type: 'CUSTOMER',
      opening_paise: 1_000_000,
      status: 'ACTIVE',
    });
  }
  accounts.push({ account_id: 'CLEARING', type: 'CLEARING', opening_paise: 0, status: 'ACTIVE' });
  return accounts;
}

export function defaultAcquirerSeed() {
  const accounts = [];
  for (let i = 1; i <= 5; i += 1) {
    accounts.push({
      account_id: `merch-${String(i).padStart(2, '0')}`,
      type: 'MERCHANT',
      opening_paise: 0,
      status: 'ACTIVE',
    });
  }
  accounts.push({ account_id: 'CLEARING', type: 'CLEARING', opening_paise: 0, status: 'ACTIVE' });
  return accounts;
}

export function makeUuid() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export const api = {
  // Supervisor controls
  supStatus: (node) => request(`/cockpit-api/sup-${node}/status`),
  supKill: (node) => request(`/cockpit-api/sup-${node}/kill`, { method: 'POST' }),
  supStart: (node) => request(`/cockpit-api/sup-${node}/start`, { method: 'POST' }),

  // Health
  health: (node) => request(`/cockpit-api/${node}/health`),

  // Snapshots & read views
  switchSnapshot: () => request('/cockpit-api/switch/snapshot'),
  bankSnapshot: (node) => request(`/cockpit-api/${node}/snapshot`),

  // Payments & reversals
  sendPayment: (payload, idemKey) =>
    request('/cockpit-api/switch/payments', {
      method: 'POST',
      headers: { 'Idempotency-Key': idemKey },
      body: JSON.stringify(payload),
    }),
  reversePayment: (txnId, idemKey, clientId = 'cockpit-operator') =>
    request(`/cockpit-api/switch/payments/${txnId}/reverse`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idemKey },
      body: JSON.stringify({ client_id: clientId }),
    }),

  // Admin resets & seeds (SIMULATION ONLY)
  resetNode: (node, mode = 'resilient') =>
    request(`/cockpit-api/${node}/_admin/reset?mode=${mode}`, { method: 'POST' }),
  resetRecon: () => request('/cockpit-api/reconciler/_admin/reset', { method: 'POST' }),
  seedBank: (node, accounts) =>
    request(`/cockpit-api/${node}/_admin/seed`, {
      method: 'POST',
      body: JSON.stringify({ accounts }),
    }),

  // Crash points & force abort (SIMULATION ONLY)
  armCrash: (node, point) =>
    request(`/cockpit-api/${node}/_chaos/crashpoint`, {
      method: 'POST',
      body: JSON.stringify({ point }),
    }),
  forceAbort: (node, txnId) =>
    request(`/cockpit-api/${node}/_chaos/force-abort/${txnId}`, { method: 'POST' }),

  // Chaos proxy rules & events
  getRules: () => request('/rules'),
  addRule: (rule) => request('/rules', { method: 'POST', body: JSON.stringify(rule) }),
  clearRules: () => request('/rules/clear', { method: 'POST' }),
  clearSchedule: () => request('/schedule/clear', { method: 'POST' }),
  getEvents: (limit = 60) => request(`/events?limit=${limit}`),
  clearEvents: () => request('/events/clear', { method: 'POST' }),

  // Reconciler
  runReconcile: (graceS = 0) =>
    request(`/cockpit-api/reconciler/reconcile/run?grace_s=${graceS}`, { method: 'POST' }),
  getDiscrepancies: () => request('/cockpit-api/reconciler/reconcile/discrepancies'),
  getRuns: () => request('/cockpit-api/reconciler/reconcile/runs'),
  getInvariants: () => request('/cockpit-api/reconciler/reconcile/invariants'),
  ackDiscrepancy: (id, note) =>
    request(`/cockpit-api/reconciler/reconcile/discrepancies/${id}/acknowledge`, {
      method: 'POST',
      body: JSON.stringify({ note }),
    }),

  // Benchmarks
  getBenchResults: () => request('/bench-results'),
};
