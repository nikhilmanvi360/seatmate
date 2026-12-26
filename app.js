/**
 * Seatmate Passenger Portal (`app.js`)
 * Powered by the versioned /api/v1 REST API + Server-Sent Events (/api/v1/events).
 */

const TOKEN_KEY = 'seatmate_auth_token';

let servicesData = { services: [], seatTypes: [] };
let token = localStorage.getItem(TOKEN_KEY) || '';
let meUser = null;
let myJourneys = [];
let selectedJourneyId = '';
let myJourney = null;
let matches = [];
let chainMatches = [];
let incoming = [];
let outgoing = [];
let seatMap = null;
let eventSource = null;
let pollTimer = null;
let countdownTimer = null;
let isRefreshing = false;
let pendingConfirmId = null;
let pendingRequestTarget = null;
let notifications = [];
let unreadNotifs = 0;
let lastStatusSnapshot = new Map();
let coachFilter = 'all';

function esc(v) {
  return String(v ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function fmtTime(iso) {
  try {
    return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

function makeIdemKey() {
  return (crypto?.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`);
}

function showToast(msg, variant = 'info') {
  const el = document.createElement('div');
  el.className = `toast is-${variant}`;
  el.textContent = msg;
  document.getElementById('toast-region').appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function api(url, opts = {}, idempotent = false) {
  const headers = {
    'Content-Type': 'application/json',
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(idempotent ? { 'Idempotency-Key': makeIdemKey() } : {}),
    ...(opts.headers || {}),
  };
  const res = await fetch(url, { ...opts, headers });
  const data = await res.json().catch(() => ({ ok: false, error: 'Network or server error' }));
  return { status: res.status, data };
}

function setLive(ok) {
  const el = document.getElementById('live-indicator');
  if (!el) return;
  el.classList.toggle('is-offline', !ok);
  el.innerHTML = `<i class="live-dot"></i> ${ok ? 'Live' : 'Reconnecting'}`;
}

function connectRealtime() {
  if (eventSource) eventSource.close();
  if (pollTimer) clearInterval(pollTimer);
  try {
    eventSource = new EventSource('/api/v1/events');
    eventSource.onopen = () => setLive(true);
    eventSource.onmessage = () => { if (token) refreshAll(); };
    eventSource.onerror = () => setLive(false);
  } catch {
    setLive(false);
  }
  pollTimer = setInterval(() => {
    if (token && document.visibilityState === 'visible') refreshAll();
  }, 5000);
}

function seatPoints(seatType) {
  return ({ Window: 100, 'Lower Berth': 100, Front: 60, Aisle: 40, 'Upper Berth': 40 })[seatType] || 50;
}

function parseReason(note) {
  const s = String(note || '');
  const m = s.match(/^\[REASON:\s*([^\]]+)\]\s*(.*)$/i);
  if (m) return { reason: m[1].trim(), text: m[2].trim() };
  return { reason: '', text: s.trim() };
}

function buildQrSvg(seedText) {
  // Deterministic 11x11 inline SVG verification matrix (zero external deps)
  let hash = 2166136261;
  for (let i = 0; i < seedText.length; i++) {
    hash ^= seedText.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const n = 11;
  const cell = 10;
  const rects = [];
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      const corner = (x < 3 && y < 3) || (x >= n - 3 && y < 3) || (x < 3 && y >= n - 3);
      const border = corner && (x === 0 || x === 2 || x === n - 3 || x === n - 1 || y === 0 || y === 2 || y === n - 3 || y === n - 1 || ((x === 1 || x === n - 2) && (y === 1 || y === n - 2)));
      const bit = (((hash >>> ((x * 7 + y * 13) % 24)) ^ (x * 3 + y * 5)) & 1) === 1;
      if (corner ? border : bit) {
        rects.push(`<rect x="${x * cell}" y="${y * cell}" width="${cell}" height="${cell}" rx="1.5" fill="#0f172a"/>`);
      }
    }
  }
  return `<svg width="${n * cell}" height="${n * cell}" viewBox="0 0 ${n * cell} ${n * cell}" aria-label="Swap pass verification code">${rects.join('')}</svg>`;
}

function openSwapPass(req) {
  const isReq = req.requesterJourneyId === myJourney?.id;
  const oldSeat = isReq ? req.requesterSeatSnapshot : req.recipientSeatSnapshot;
  const newSeat = isReq ? req.recipientSeatSnapshot : req.requesterSeatSnapshot;
  const codeText = `${req.id}|${req.serviceId}|${req.travelDate}|${oldSeat}->${newSeat}`;
  document.getElementById('swap-pass-body').innerHTML = `
    <div class="swap-pass-qr">${buildQrSvg(codeText)}</div>
    <div style="font-size: 0.76rem; color: var(--text-muted);">Present to Conductor / TTE for verification</div>
    <div class="swap-visual" style="width: 100%; justify-content: center; font-size: 1rem;">
      <span>Old <strong>Seat ${esc(oldSeat)}</strong></span>
      <span class="swap-arrow">→</span>
      <span style="color: var(--success);">New <strong>Seat ${esc(newSeat)}</strong></span>
    </div>
    <div class="muted">${esc(req.serviceId)} · ${esc(req.travelDate)} · Ref <code>${esc(req.id)}</code></div>
    <div class="pts-pill">+${seatPoints(isReq ? req.requesterTypeSnapshot : req.recipientTypeSnapshot)} Reward Points Credited</div>
    <div class="muted" style="font-size: 0.72rem;">Confirmed ${esc(fmtTime(req.completedAt || req.requestedAt))} · App-managed swap record</div>
  `;
  document.getElementById('swap-pass-dialog').showModal();
}

function pushNotification(text) {
  notifications.unshift({ text, time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) });
  if (notifications.length > 25) notifications.length = 25;
  unreadNotifs++;
  renderNotifications();
  if (typeof Notification !== 'undefined' && Notification.permission === 'granted' && document.visibilityState !== 'visible') {
    try { new Notification('Seatmate', { body: text }); } catch {}
  }
}

function renderNotifications() {
  const countEl = document.getElementById('notif-count');
  const listEl = document.getElementById('notif-list');
  if (!countEl || !listEl) return;
  countEl.hidden = unreadNotifs === 0;
  countEl.textContent = String(unreadNotifs);
  if (!notifications.length) {
    listEl.innerHTML = `<li class="muted" style="text-align:center;padding:0.5rem;">No new notifications yet.</li>`;
    return;
  }
  listEl.innerHTML = notifications
    .map((n) => `<li class="notif-item"><div>${esc(n.text)}</div><div class="muted" style="font-size:0.7rem;">${esc(n.time)}</div></li>`)
    .join('');
}

function detectStatusChanges(inList, outList) {
  const current = new Map();
  for (const r of [...inList, ...outList]) {
    current.set(r.id, r.status);
    const prev = lastStatusSnapshot.get(r.id);
    if (lastStatusSnapshot.size > 0 && prev !== r.status) {
      if (!prev && inList.some((x) => x.id === r.id)) {
        pushNotification(`New swap request for Seat ${r.recipientSeatSnapshot} from ${r.requesterName}.`);
      } else if (prev && prev !== r.status) {
        pushNotification(`Request ${r.id.slice(0, 8)} changed: ${prev} → ${r.status}.`);
      }
    }
  }
  lastStatusSnapshot = current;
}

function startCountdown(expiresAtIso) {
  if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
  const pill = document.getElementById('lock-countdown-pill');
  if (!pill || !expiresAtIso) return;
  const targetMs = new Date(expiresAtIso).getTime();
  const tick = () => {
    const diff = Math.max(0, Math.floor((targetMs - Date.now()) / 1000));
    const mm = String(Math.floor(diff / 60)).padStart(2, '0');
    const ss = String(diff % 60).padStart(2, '0');
    pill.textContent = `⏱ ${mm}:${ss} left`;
    if (diff === 0) {
      clearInterval(countdownTimer);
      countdownTimer = null;
      refreshAll(true);
    }
  };
  tick();
  countdownTimer = setInterval(tick, 1000);
}

function populateServiceDropdowns() {
  const jSel = document.getElementById('r-journey');
  jSel.innerHTML = servicesData.services
    .map((s) => `<option value="${esc(s.id)}">${esc(s.transportType)} · ${esc(s.name)}</option>`)
    .join('');

  const fillStops = (id) => {
    const svc = servicesData.services.find((s) => s.id === id);
    if (!svc) return;
    document.getElementById('r-boarding').innerHTML = svc.orderedStops
      .map((s, i) => `<option value="${esc(s)}"${i === 0 ? ' selected' : ''}>${esc(s)}</option>`)
      .join('');
    document.getElementById('r-destination').innerHTML = svc.orderedStops
      .map((s, i) => `<option value="${esc(s)}"${i === svc.orderedStops.length - 1 ? ' selected' : ''}>${esc(s)}</option>`)
      .join('');
  };
  fillStops(jSel.value);
  jSel.onchange = () => fillStops(jSel.value);

  const fillTypes = (elId, selected) => {
    document.getElementById(elId).innerHTML = servicesData.seatTypes
      .map((t) => `<option value="${esc(t)}"${t === selected ? ' selected' : ''}>${esc(t)}</option>`)
      .join('');
  };
  fillTypes('r-seat-type', 'Window');
  fillTypes('r-pref-type', 'Aisle');

  // Also populate Add Another Journey modal dropdowns
  const ajSel = document.getElementById('aj-service');
  if (ajSel) {
    ajSel.innerHTML = servicesData.services
      .map((s) => `<option value="${esc(s.id)}">${esc(s.transportType)} · ${esc(s.name)}</option>`)
      .join('');
    const fillAjStops = (id) => {
      const svc = servicesData.services.find((s) => s.id === id);
      if (!svc) return;
      document.getElementById('aj-boarding').innerHTML = svc.orderedStops.map((s, i) => `<option value="${esc(s)}"${i === 0 ? ' selected' : ''}>${esc(s)}</option>`).join('');
      document.getElementById('aj-dest').innerHTML = svc.orderedStops.map((s, i) => `<option value="${esc(s)}"${i === svc.orderedStops.length - 1 ? ' selected' : ''}>${esc(s)}</option>`).join('');
    };
    fillAjStops(ajSel.value);
    ajSel.onchange = () => fillAjStops(ajSel.value);
    fillTypes('aj-seat-type', 'Aisle');
    fillTypes('aj-pref-type', 'Window');
  }
}

function switchAuthTab(tab) {
  document.querySelectorAll('.auth-tab').forEach((b) => {
    const active = b.dataset.authTab === tab;
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-selected', String(active));
  });
  document.getElementById('register-form').hidden = tab !== 'register';
  document.getElementById('login-form').hidden = tab !== 'login';
}

function switchAppTab(tab) {
  document.querySelectorAll('.tab').forEach((b) => {
    const active = b.dataset.tab === tab;
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-selected', String(active));
  });
  document.querySelectorAll('.tab-panel').forEach((p) => { p.hidden = p.id !== `panel-${tab}`; });
}

function showAuth() {
  document.getElementById('auth-view').hidden = false;
  document.getElementById('app-view').hidden = true;
}

function showApp() {
  document.getElementById('auth-view').hidden = true;
  document.getElementById('app-view').hidden = false;
}

async function refreshAll(skipMe = false) {
  if (!token) return showAuth();
  if (isRefreshing) return;
  isRefreshing = true;
  try {
    if (!skipMe || !meUser) {
      const meRes = await api('/api/v1/me');
      if (meRes.status === 401) {
        token = '';
        meUser = null;
        localStorage.removeItem(TOKEN_KEY);
        return showAuth();
      }
      if (!meRes.data.ok) {
        // Do NOT kick user out on transient network/5xx errors
        return;
      }
      meUser = meRes.data.user;
    }

    const jRes = await api('/api/v1/me/journeys');
    if (jRes.status === 401) {
      token = '';
      meUser = null;
      localStorage.removeItem(TOKEN_KEY);
      return showAuth();
    }
    if (!jRes.data.ok) return;

    myJourneys = jRes.data.journeys || [];
    if (!myJourneys.some((j) => j.id === selectedJourneyId)) {
      selectedJourneyId = myJourneys[0]?.id || '';
    }
    myJourney = myJourneys.find((j) => j.id === selectedJourneyId) || null;

    if (myJourney) {
      const [mRes, cRes, inRes, outRes, mapRes] = await Promise.all([
        api(`/api/v1/journeys/${encodeURIComponent(myJourney.id)}/matches`),
        api(`/api/v1/journeys/${encodeURIComponent(myJourney.id)}/chain-matches`),
        api('/api/v1/exchange-requests?direction=incoming'),
        api('/api/v1/exchange-requests?direction=outgoing'),
        api(`/api/v1/services/${encodeURIComponent(myJourney.serviceId)}/seat-map?travelDate=${encodeURIComponent(myJourney.travelDate)}`),
      ]);
      if (mRes.data.ok) matches = mRes.data.matches || [];
      if (cRes.data.ok) chainMatches = cRes.data.chains || [];
      if (inRes.data.ok) incoming = inRes.data.requests || [];
      if (outRes.data.ok) outgoing = outRes.data.requests || [];
      if (mapRes.data.ok) seatMap = mapRes.data;
      detectStatusChanges(incoming, outgoing);
    } else {
      matches = [];
      chainMatches = [];
      incoming = [];
      outgoing = [];
      seatMap = null;
    }

    showApp();
    renderApp();
  } finally {
    isRefreshing = false;
  }
}

function renderApp() {
  document.getElementById('topbar-user-name').textContent = meUser.displayName;
  document.getElementById('topbar-user-id').textContent = meUser.email;

  if (!myJourney) {
    document.getElementById('topbar-journey-label').textContent = 'No journey registered';
    document.getElementById('ticket-title').textContent = 'No Active Journey';
    document.getElementById('ticket-meta').textContent = 'Click "+ Add Journey" above to register a seat.';
    document.getElementById('ticket-seat').textContent = '—';
    document.getElementById('ticket-seat-type').textContent = '—';
    document.getElementById('route-bar').innerHTML = '';
    document.getElementById('confirmation-banner').innerHTML = '';
    document.getElementById('journey-switcher').hidden = true;
    document.getElementById('matches-grid').innerHTML = '<div class="empty-state" style="grid-column:1/-1;">Add a journey to find matching seats.</div>';
    document.getElementById('incoming-list').innerHTML = '<div class="empty-state">No incoming exchange requests.</div>';
    document.getElementById('outgoing-list').innerHTML = '<div class="empty-state">No outgoing exchange requests.</div>';
    document.getElementById('coach-grid').innerHTML = '';
    if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
    return;
  }

  const recordLabel = myJourney.source === 'operator_backed' ? 'Operator-verified' : 'App-managed';
  document.getElementById('topbar-journey-label').textContent = `${myJourney.transportType} · ${myJourney.serviceId} · ${myJourney.travelDate}`;
  document.getElementById('ticket-title').textContent = `${myJourney.serviceName}`;
  document.getElementById('ticket-meta').textContent =
    `${myJourney.fromStopName} → ${myJourney.toStopName} · ${myJourney.travelDate} · ${recordLabel} (v${myJourney.assignmentVersion})`;
  document.getElementById('ticket-seat').textContent = `Seat ${myJourney.seatNumber}`;
  document.getElementById('ticket-seat-type').textContent = myJourney.seatType;

  const switcher = document.getElementById('journey-switcher');
  if (switcher) {
    switcher.hidden = myJourneys.length <= 1;
    switcher.innerHTML = myJourneys
      .map((j) => `<option value="${esc(j.id)}"${j.id === myJourney.id ? ' selected' : ''}>${esc(j.serviceId)} · ${esc(j.travelDate)} · Seat ${esc(j.seatNumber)}</option>`)
      .join('');
  }

  const srcBadge = document.getElementById('ticket-source-badge');
  if (srcBadge) {
    const isOp = myJourney.source === 'operator_backed';
    srcBadge.className = `status-badge ${isOp ? 'badge-open' : 'badge-closed'}`;
    srcBadge.textContent = isOp ? 'Operator Verified' : 'App-Managed';
  }

  const badge = document.getElementById('ticket-status-badge');
  if (myJourney.isLocked) {
    badge.className = 'status-badge badge-locked';
    badge.textContent = 'Locked · Pending Swap';
  } else if (myJourney.willingToExchange) {
    badge.className = 'status-badge badge-open';
    badge.textContent = 'Opted In';
  } else {
    badge.className = 'status-badge badge-closed';
    badge.textContent = 'Opted Out';
  }

  const prefSel = document.getElementById('pref-select');
  prefSel.innerHTML = servicesData.seatTypes
    .map((t) => `<option value="${esc(t)}"${t === myJourney.preferredSeatType ? ' selected' : ''}>${esc(t)}</option>`)
    .join('');

  const wToggle = document.getElementById('willing-toggle');
  wToggle.checked = myJourney.willingToExchange;
  wToggle.disabled = myJourney.isLocked;
  document.getElementById('willing-label').textContent = myJourney.willingToExchange ? 'Open' : 'Paused';
  document.getElementById('willing-sub').textContent = myJourney.isLocked
    ? 'Locked during pending confirmation'
    : myJourney.willingToExchange
      ? 'Visible to eligible co-passengers'
      : 'Hidden from matching list';

  // Calculate loyalty points earned from completed swaps
  const earnedPts = [...incoming, ...outgoing]
    .filter((r) => r.status === 'completed')
    .reduce((sum, r) => sum + seatPoints(r.requesterJourneyId === myJourney.id ? r.requesterTypeSnapshot : r.recipientTypeSnapshot), 0);
  const ptsEl = document.getElementById('ticket-points');
  if (ptsEl) ptsEl.textContent = `${earnedPts} pts`;
  const winEl = document.getElementById('boarding-window-sub');
  if (winEl) {
    winEl.textContent = myJourney.isLocked ? 'Hold active · Confirm before departure' : 'Exchange window open (15m cutoff)';
  }

  const svc = servicesData.services.find((s) => s.id === myJourney.serviceId);
  const routeBar = document.getElementById('route-bar');
  if (svc) {
    routeBar.innerHTML = svc.orderedStops
      .map((stop, idx) => {
        const active = idx >= myJourney.fromStopId && idx <= myJourney.toStopId;
        const lineActive = idx >= myJourney.fromStopId && idx < myJourney.toStopId;
        const line = idx < svc.orderedStops.length - 1 ? `<span class="route-line${lineActive ? ' is-active' : ''}"></span>` : '';
        return `<span class="route-stop${active ? ' is-active' : ''}"><i class="stop-dot"></i>${esc(stop)}</span>${line}`;
      })
      .join('');
  }

  renderConfirmationBanner();
  renderMatches();
  renderRequests();
  renderCoachMap();
}

function renderConfirmationBanner() {
  const wrap = document.getElementById('confirmation-banner');
  const active = [...incoming, ...outgoing].find((r) => r.status === 'accepted');
  if (!active) {
    wrap.innerHTML = '';
    if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
    return;
  }
  const otherName = active.requesterJourneyId === myJourney.id ? active.recipientName : active.requesterName;
  wrap.innerHTML = `
    <div class="confirm-banner" role="region" aria-label="Pending swap confirmation">
      <div>
        <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap;">
          <span class="eyebrow" style="color: var(--warning);">Seats Locked · Confirmation Required</span>
          <span class="countdown-pill" id="lock-countdown-pill">⏱ --:--</span>
        </div>
        <h3 style="margin-top: 0.2rem;">Seat ${esc(active.recipientSeatSnapshot)} ⇄ Seat ${esc(active.requesterSeatSnapshot)}</h3>
        <p class="muted" style="color: #78350f; margin-top: 0.15rem;">
          Accepted with <strong>${esc(otherName)}</strong>. Cancel to release the lock and reopen eligible competing requests.
        </p>
      </div>
      <div class="item-actions">
        <button type="button" class="btn btn-danger" data-action="cancel" data-id="${esc(active.id)}">Cancel &amp; Release</button>
        <button type="button" class="btn btn-success" data-action="confirm" data-id="${esc(active.id)}">Confirm Final Swap</button>
      </div>
    </div>
  `;
  startCountdown(active.expiresAt);
}

function renderMatches() {
  const mutualOnly = document.getElementById('mutual-only-toggle').checked;
  let list = matches;
  document.getElementById('badge-matches').textContent = String(list.length);
  if (mutualOnly) list = list.filter((m) => m.preference.level === 'mutual');

  document.getElementById('matches-sub').textContent =
    `${myJourney.serviceId} (${myJourney.travelDate}) · Seat ${myJourney.seatNumber} (${myJourney.seatType}) · Seeking ${myJourney.preferredSeatType}`;

  const grid = document.getElementById('matches-grid');
  if (!list.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column: 1 / -1;">No eligible matches available right now.</div>`;
    return;
  }

  grid.innerHTML = list
    .map((m) => {
      const other = m.journey;
      const prefClass = m.preference.level === 'mutual' ? 'badge-mutual' : 'badge-one-way';
      let actionHtml = '';
      if (other.isLocked) {
        actionHtml = `<button type="button" class="btn btn-ghost btn-sm" disabled>Seat Locked</button>`;
      } else if (m.existingRequest) {
        actionHtml = `<span class="status-badge badge-${esc(m.existingRequest.status)}">${esc(m.existingRequest.status)}</span>`;
      } else if (myJourney.isLocked) {
        actionHtml = `<button type="button" class="btn btn-ghost btn-sm" disabled>Your Seat Locked</button>`;
      } else {
        actionHtml = `<button type="button" class="btn btn-primary btn-sm" data-action="open-request" data-target="${esc(other.id)}" data-name="${esc(other.displayName)}" data-seat="${esc(other.seatNumber)}" data-type="${esc(other.seatType)}">Request Swap</button>`;
      }
      return `
        <article class="item-card${other.isLocked ? ' is-accepted' : ''}">
          <div class="item-top">
            <div>
              <div class="item-title">${esc(other.displayName)}</div>
              <div class="muted">${esc(other.fromStopName)} → ${esc(other.toStopName)}</div>
            </div>
            <span class="status-badge ${prefClass}">${esc(m.preference.label)}</span>
          </div>
          <div class="swap-visual">
            <span><strong>Seat ${esc(other.seatNumber)}</strong> (${esc(other.seatType)})</span>
            <span class="swap-arrow">→</span>
            <span>Wants ${esc(other.preferredSeatType)}</span>
          </div>
          <div class="muted">Overlap: <strong>${esc(m.overlap.overlapFrom)} → ${esc(m.overlap.overlapTo)}</strong></div>
          <div class="item-actions" style="justify-content: space-between; align-items: center;">
            <div style="display:flex;gap:0.35rem;align-items:center;flex-wrap:wrap;">
              <span class="status-badge ${other.isLocked ? 'badge-locked' : 'badge-open'}">${other.isLocked ? 'Locked' : 'Available'}</span>
              <span class="pts-pill">+${esc(m.incentivePoints || seatPoints(myJourney.seatType))} pts</span>
            </div>
            ${actionHtml}
          </div>
        </article>
      `;
    })
    .join('');

  // Render 3-Way Chain Swap Opportunities (when any exist)
  const chainWrap = document.getElementById('chain-matches-wrap');
  if (chainWrap) {
    if (!chainMatches.length) {
      chainWrap.innerHTML = '';
    } else {
      chainWrap.innerHTML = `
        <h3 style="font-size:0.95rem;margin-bottom:0.55rem;">3-Way Chain Swap Opportunities</h3>
        <div class="stack">
          ${chainMatches.map((ch) => `
            <div class="chain-card">
              <div class="muted" style="color:#3730a3;font-weight:700;">Multi-passenger preference cycle detected</div>
              <div class="chain-flow">
                ${ch.legs.map((l) => `<span><strong>${esc(l.role)}</strong> (Seat ${esc(l.seatNumber)} ${esc(l.seatType)} → wants ${esc(l.wants)})</span>`).join(' <span class="swap-arrow">→</span> ')}
                <span class="swap-arrow">→</span> <span><strong>Back to You</strong></span>
              </div>
            </div>
          `).join('')}
        </div>
      `;
    }
  }
}

function statusBadge(status) {
  const map = {
    pending: ['badge-pending', 'Pending'],
    accepted: ['badge-accepted', 'Accepted · Locked'],
    rejected: ['badge-rejected', 'Rejected'],
    unavailable: ['badge-rejected', 'Unavailable'],
    withdrawn: ['badge-cancelled', 'Withdrawn'],
    cancelled: ['badge-cancelled', 'Cancelled'],
    expired: ['badge-cancelled', 'Expired'],
    completed: ['badge-completed', 'Completed'],
    failed: ['badge-rejected', 'Failed'],
  };
  const [cls, label] = map[status] || ['badge-closed', status];
  return `<span class="status-badge ${cls}">${esc(label)}</span>`;
}

function renderRequests() {
  const activeCount = [...incoming, ...outgoing].filter((r) => r.status === 'pending' || r.status === 'accepted').length;
  document.getElementById('badge-requests').textContent = String(activeCount);

  const inEl = document.getElementById('incoming-list');
  if (!incoming.length) {
    inEl.innerHTML = `<div class="empty-state">No incoming exchange requests.</div>`;
  } else {
    inEl.innerHTML = incoming
      .map((r) => {
        const overlapText = r.overlap?.compatible ? `${r.overlap.overlapFrom} → ${r.overlap.overlapTo}` : '—';
        let actions = '';
        if (r.status === 'pending') {
          actions = `
            <div class="item-actions">
              <button type="button" class="btn btn-success btn-sm" data-action="accept" data-id="${esc(r.id)}" ${myJourney.isLocked ? 'disabled' : ''}>Accept &amp; Lock</button>
              <button type="button" class="btn btn-danger btn-sm" data-action="reject" data-id="${esc(r.id)}">Reject</button>
            </div>
          `;
        } else if (r.status === 'accepted') {
          actions = `
            <div class="item-actions">
              <button type="button" class="btn btn-success btn-sm" data-action="confirm" data-id="${esc(r.id)}">Confirm Swap</button>
              <button type="button" class="btn btn-danger btn-sm" data-action="cancel" data-id="${esc(r.id)}">Cancel &amp; Release</button>
            </div>
          `;
        } else if (r.status === 'completed') {
          actions = `<div class="item-actions"><button type="button" class="btn btn-primary btn-sm" data-action="view-pass" data-id="${esc(r.id)}">View Swap Pass</button></div>`;
        }
        const parsedNote = parseReason(r.note);
        return `
          <div class="item-card is-${esc(r.status)}">
            <div class="item-top">
              <div><div class="item-title">${esc(r.requesterName)}</div><div class="muted">${esc(r.id)} · ${esc(fmtTime(r.requestedAt))}</div></div>
              ${statusBadge(r.status)}
            </div>
            <div style="display:flex;gap:0.4rem;flex-wrap:wrap;align-items:center;">
              ${parsedNote.reason ? `<span class="reason-pill">${esc(parsedNote.reason)}</span>` : ''}
              <span class="pts-pill">+${seatPoints(r.recipientTypeSnapshot)} pts reward</span>
            </div>
            <div class="swap-visual">
              <span><strong>Seat ${esc(r.requesterSeatSnapshot)}</strong> (${esc(r.requesterTypeSnapshot)})</span>
              <span class="swap-arrow">⇄</span>
              <span><strong>Your Seat ${esc(r.recipientSeatSnapshot)}</strong> (${esc(r.recipientTypeSnapshot)})</span>
            </div>
            <div class="muted">Shared segment: <strong>${esc(overlapText)}</strong></div>
            ${parsedNote.text ? `<div class="muted">“${esc(parsedNote.text)}”</div>` : ''}
            ${r.resolutionReason ? `<div class="reason-box">${esc(r.resolutionReason)}</div>` : ''}
            ${actions}
          </div>
        `;
      })
      .join('');
  }

  const outEl = document.getElementById('outgoing-list');
  if (!outgoing.length) {
    outEl.innerHTML = `<div class="empty-state">No outgoing exchange requests.</div>`;
  } else {
    outEl.innerHTML = outgoing
      .map((r) => {
        let actions = '';
        if (r.status === 'pending' || r.status === 'unavailable') {
          actions = `<div class="item-actions"><button type="button" class="btn btn-ghost btn-sm" data-action="withdraw" data-id="${esc(r.id)}">Withdraw</button></div>`;
        } else if (r.status === 'accepted') {
          actions = `
            <div class="item-actions">
              <button type="button" class="btn btn-success btn-sm" data-action="confirm" data-id="${esc(r.id)}">Confirm Swap</button>
              <button type="button" class="btn btn-danger btn-sm" data-action="cancel" data-id="${esc(r.id)}">Cancel &amp; Release</button>
            </div>
          `;
        } else if (r.status === 'completed') {
          actions = `<div class="item-actions"><button type="button" class="btn btn-primary btn-sm" data-action="view-pass" data-id="${esc(r.id)}">View Swap Pass</button></div>`;
        }
        const parsedOut = parseReason(r.note);
        return `
          <div class="item-card is-${esc(r.status)}">
            <div class="item-top">
              <div><div class="item-title">To ${esc(r.recipientName)}</div><div class="muted">${esc(r.id)} · ${esc(fmtTime(r.requestedAt))}</div></div>
              ${statusBadge(r.status)}
            </div>
            ${parsedOut.reason ? `<div><span class="reason-pill">${esc(parsedOut.reason)}</span></div>` : ''}
            <div class="swap-visual">
              <span><strong>Your Seat ${esc(r.requesterSeatSnapshot)}</strong> (${esc(r.requesterTypeSnapshot)})</span>
              <span class="swap-arrow">⇄</span>
              <span><strong>Seat ${esc(r.recipientSeatSnapshot)}</strong> (${esc(r.recipientTypeSnapshot)})</span>
            </div>
            ${r.resolutionReason ? `<div class="reason-box">${esc(r.resolutionReason)}</div>` : ''}
            ${actions}
          </div>
        `;
      })
      .join('');
  }
}

function renderCoachMap() {
  if (!seatMap) return;
  document.getElementById('coach-title').textContent = `Coach Seat Map — ${seatMap.service.name}`;
  const frontLbl = document.getElementById('coach-front-label');
  if (frontLbl) {
    frontLbl.textContent = myJourney.transportType === 'Bus' ? 'FRONT · DRIVER' : 'FRONT · ENGINE / VESTIBULE';
  }

  const bySeat = new Map(seatMap.seats.map((s) => [s.seatNumber.toUpperCase(), s]));
  const layout = seatMap.service.seatLayout;

  let openCount = 0;
  let matchCount = 0;
  let lockedCount = 0;
  let closedCount = 0;
  let emptyCount = 0;

  const tileHtml = (seat) => {
    if (!seat) return `<div></div>`;
    const occ = bySeat.get(seat.number.toUpperCase());
    const seatType = occ ? occ.seatType : seat.type;
    let cls = '';
    let tagText = 'Free';
    let clickAttrs = '';
    let isMatch = false;

    if (!occ) {
      emptyCount++;
    } else if (occ.isLocked) {
      cls = 'is-locked';
      tagText = '🔒 Locked';
      lockedCount++;
    } else if (occ.isMine) {
      cls = 'is-you';
      tagText = 'Your Seat';
    } else if (occ.willingToExchange) {
      openCount++;
      isMatch = seatType === myJourney.preferredSeatType;
      if (isMatch) {
        cls = 'is-match';
        tagText = '★ Match';
        matchCount++;
      } else {
        cls = 'is-open';
        tagText = 'Swap';
      }
      if (!myJourney.isLocked) {
        cls += ' is-clickable';
        clickAttrs = `role="button" tabindex="0" title="Click to request swap for Seat ${esc(occ.seatNumber)}" data-action="open-request" data-target="${esc(occ.journeyId)}" data-name="${esc(occ.displayName)}" data-seat="${esc(occ.seatNumber)}" data-type="${esc(occ.seatType)}"`;
      }
    } else {
      cls = 'is-closed';
      tagText = 'Closed';
      closedCount++;
    }

    const dimmed =
      (coachFilter === 'open' && !cls.includes('is-open') && !cls.includes('is-match') && !cls.includes('is-you')) ||
      (coachFilter === 'match' && !isMatch && !cls.includes('is-you'));

    return `
      <div class="seat-tile ${cls}${dimmed ? ' is-dimmed' : ''}" ${clickAttrs}>
        <div class="seat-tile-head"><span>${esc(seat.number)}</span><span class="seat-sub">${esc(seatType.replace(' Berth', ''))}</span></div>
        <div class="seat-occ">${occ ? esc(occ.isMine ? 'You' : occ.displayName) : 'Unlisted'}</div>
        <span class="seat-tag-mini">${esc(tagText)}</span>
      </div>
    `;
  };

  const rows = [];
  const hasFiveSeatBench = layout.length === 45;
  const standardCount = hasFiveSeatBench ? 40 : layout.length;

  for (let i = 0; i < standardCount; i += 4) {
    const rowNum = Math.floor(i / 4) + 1;
    rows.push(`
      <div class="coach-row">
        ${tileHtml(layout[i])}
        ${tileHtml(layout[i + 1])}
        <div class="aisle-gap"><span class="aisle-row-num">R${rowNum}</span></div>
        ${tileHtml(layout[i + 2])}
        ${tileHtml(layout[i + 3])}
      </div>
    `);
  }

  if (hasFiveSeatBench) {
    rows.push(`
      <div class="coach-exit-strip">
        <span>↖ REAR DOOR</span>
        <span>REAR 5-SEATER BENCH (41–45)</span>
      </div>
      <div class="coach-row-5">
        ${layout.slice(40, 45).map((s) => tileHtml(s)).join('')}
      </div>
    `);
  }
  document.getElementById('coach-grid').innerHTML = rows.join('');

  const summaryBar = document.getElementById('coach-summary-bar');
  if (summaryBar) {
    summaryBar.innerHTML = `
      <span class="coach-stat" style="color:var(--success);">${openCount} Open</span>
      <span class="coach-stat" style="color:#15803d;">★ ${matchCount} Match Your Pref</span>
      <span class="coach-stat" style="color:var(--warning);">${lockedCount} Locked</span>
      <span class="coach-stat">${closedCount} Closed</span>
      <span class="coach-stat" style="color:var(--text-muted);">${emptyCount} Unlisted</span>
    `;
  }
}

function enableClosedByFallback() {
  if ('closedBy' in HTMLDialogElement.prototype) return;
  const outside = (e, d) => {
    const r = d.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let downOut = false;
    dialog.addEventListener('pointerdown', (e) => { downOut = outside(e, dialog); });
    dialog.addEventListener('pointerup', (e) => { if (downOut && outside(e, dialog)) dialog.close(); });
  }
}

async function loadServices(retries = 3) {
  for (let attempt = 1; attempt <= retries; attempt++) {
    try {
      const { status, data } = await api('/api/v1/services');
      if (status === 200 && data.ok && Array.isArray(data.services) && data.services.length > 0) {
        servicesData = data;
        populateServiceDropdowns();
        return true;
      }
    } catch {
      // retry below
    }
    if (attempt < retries) {
      await new Promise((r) => setTimeout(r, 1200 * attempt));
    }
  }
  showToast('Could not load routes from server. Retrying on refresh...', 'error');
  return false;
}

async function init() {
  enableClosedByFallback();
  await loadServices(3);

  document.querySelectorAll('.auth-tab').forEach((b) => b.addEventListener('click', () => switchAuthTab(b.dataset.authTab)));
  document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => switchAppTab(b.dataset.tab)));
  document.querySelectorAll('[data-coach-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      coachFilter = btn.dataset.coachFilter;
      document.querySelectorAll('[data-coach-filter]').forEach((b) => b.classList.toggle('is-active', b === btn));
      if (seatMap) renderCoachMap();
    });
  });
  document.getElementById('mutual-only-toggle').addEventListener('change', () => { if (myJourney) renderMatches(); });

  document.getElementById('register-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = document.getElementById('register-error');
    const submitBtn = e.target.querySelector('button[type="submit"]');
    const origText = submitBtn.textContent;
    errEl.hidden = true;
    submitBtn.disabled = true;
    submitBtn.textContent = 'Creating account...';
    const fd = new FormData(e.target);
    try {
      const authRes = await api('/api/v1/auth/register', {
        method: 'POST',
        body: JSON.stringify({
          displayName: fd.get('displayName'),
          email: fd.get('email'),
          password: fd.get('password'),
        }),
      });
      if (!authRes.data.ok) {
        errEl.textContent = authRes.data.error || 'Registration failed.';
        errEl.hidden = false;
        return;
      }
      token = authRes.data.token;
      meUser = authRes.data.user;
      localStorage.setItem(TOKEN_KEY, token);

      const jRes = await api('/api/v1/journeys', {
        method: 'POST',
        body: JSON.stringify({
          serviceId: fd.get('serviceId'),
          travelDate: fd.get('travelDate'),
          fromStop: fd.get('fromStop'),
          toStop: fd.get('toStop'),
          seatNumber: fd.get('seatNumber'),
          seatType: fd.get('seatType'),
          preferredSeatType: fd.get('preferredSeatType'),
          willingToExchange: document.getElementById('r-willing').checked,
          bookingRef: fd.get('bookingRef'),
        }),
      });
      if (!jRes.data.ok) {
        errEl.textContent = `${jRes.data.error || 'Seat registration failed.'} Account was created — please pick an available seat or sign in.`;
        errEl.hidden = false;
        return;
      }
      selectedJourneyId = jRes.data.journey?.id || '';
      e.target.reset();
      document.getElementById('r-date').value = '2026-12-26';
      document.getElementById('r-willing').checked = true;
      showToast('Account created & seat registered.', 'success');
      await refreshAll(true);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = origText;
    }
  });

  document.getElementById('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = document.getElementById('login-error');
    const submitBtn = e.target.querySelector('button[type="submit"]');
    errEl.hidden = true;
    const origText = submitBtn.textContent;
    submitBtn.disabled = true;
    submitBtn.textContent = 'Signing in...';
    try {
      const res = await api('/api/v1/auth/login', {
        method: 'POST',
        body: JSON.stringify({
          email: document.getElementById('l-email').value.trim(),
          password: document.getElementById('l-password').value,
        }),
      });
      if (!res.data.ok) {
        errEl.textContent = res.data.error || 'Sign in failed.';
        errEl.hidden = false;
        return;
      }
      token = res.data.token;
      meUser = res.data.user;
      localStorage.setItem(TOKEN_KEY, token);
      e.target.reset();
      await refreshAll(true);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = origText;
    }
  });

  document.getElementById('signout-btn').addEventListener('click', async () => {
    await api('/api/v1/auth/logout', { method: 'POST' });
    token = '';
    meUser = null;
    myJourneys = [];
    selectedJourneyId = '';
    localStorage.removeItem(TOKEN_KEY);
    showAuth();
  });

  // Journey Switcher (upgrade #3)
  document.getElementById('journey-switcher').addEventListener('change', async (e) => {
    selectedJourneyId = e.target.value;
    await refreshAll(true);
  });

  // Add Another Journey modal (upgrade #3)
  const addJDialog = document.getElementById('add-journey-dialog');
  document.getElementById('add-journey-btn').addEventListener('click', async () => {
    document.getElementById('add-journey-error').hidden = true;
    if (!servicesData.services.length) {
      await loadServices(2);
    }
    addJDialog.showModal();
  });
  document.getElementById('close-add-journey-btn').addEventListener('click', () => addJDialog.close());
  document.getElementById('cancel-add-journey-btn').addEventListener('click', () => addJDialog.close());
  document.getElementById('add-journey-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = document.getElementById('add-journey-error');
    errEl.hidden = true;
    const res = await api('/api/v1/journeys', {
      method: 'POST',
      body: JSON.stringify({
        serviceId: document.getElementById('aj-service').value,
        travelDate: document.getElementById('aj-date').value,
        fromStop: document.getElementById('aj-boarding').value,
        toStop: document.getElementById('aj-dest').value,
        seatNumber: document.getElementById('aj-seat-num').value,
        seatType: document.getElementById('aj-seat-type').value,
        preferredSeatType: document.getElementById('aj-pref-type').value,
        willingToExchange: true,
      }),
    });
    if (!res.data.ok) {
      errEl.textContent = res.data.error || 'Could not add journey.';
      errEl.hidden = false;
      return;
    }
    selectedJourneyId = res.data.journey?.id || '';
    addJDialog.close();
    e.target.reset();
    document.getElementById('aj-date').value = '2026-12-26';
    showToast('New journey added!', 'success');
    await refreshAll(true);
  });

  // Notifications popover & browser alerts (upgrade #8)
  const notifPop = document.getElementById('notif-popover');
  const notifBtn = document.getElementById('notif-toggle-btn');
  notifBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    notifPop.hidden = !notifPop.hidden;
    if (!notifPop.hidden) {
      unreadNotifs = 0;
      renderNotifications();
    }
  });
  document.addEventListener('click', (e) => {
    if (!notifPop.hidden && !notifPop.contains(e.target) && e.target !== notifBtn) {
      notifPop.hidden = true;
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !notifPop.hidden) notifPop.hidden = true;
  });
  document.getElementById('app-view').addEventListener('keydown', (e) => {
    if ((e.key === 'Enter' || e.key === ' ') && e.target.matches('[role="button"][data-action]')) {
      e.preventDefault();
      e.target.click();
    }
  });
  document.getElementById('enable-browser-notif-btn').addEventListener('click', async () => {
    if (typeof Notification === 'undefined') return showToast('Browser notifications not supported.', 'warning');
    const perm = await Notification.requestPermission();
    showToast(perm === 'granted' ? 'Browser alerts enabled!' : 'Browser alerts blocked.', perm === 'granted' ? 'success' : 'info');
  });
  renderNotifications();

  document.getElementById('pref-select').addEventListener('change', async (e) => {
    if (!myJourney) return;
    const res = await api(`/api/v1/journeys/${encodeURIComponent(myJourney.id)}/preference`, {
      method: 'PATCH',
      body: JSON.stringify({ preferredSeatType: e.target.value }),
    });
    if (res.data.ok) showToast(`Preference updated to ${e.target.value}.`, 'success');
    else showToast(res.data.error, 'error');
    await refreshAll();
  });

  document.getElementById('willing-toggle').addEventListener('change', async (e) => {
    if (!myJourney) return;
    const res = await api(`/api/v1/journeys/${encodeURIComponent(myJourney.id)}/preference`, {
      method: 'PATCH',
      body: JSON.stringify({ willingToExchange: e.target.checked }),
    });
    if (res.data.ok) showToast(e.target.checked ? 'Opted in to seat exchange.' : 'Opted out of seat exchange.', 'info');
    else showToast(res.data.error, 'error');
    await refreshAll();
  });

  const reqDialog = document.getElementById('request-dialog');
  const confirmDialog = document.getElementById('confirm-dialog');

  document.getElementById('app-view').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;

    if (action === 'open-request') {
      pendingRequestTarget = btn.dataset.target;
      document.getElementById('request-target-summary').innerHTML = `
        <div class="swap-visual">
          <span>Your <strong>Seat ${esc(myJourney.seatNumber)}</strong> (${esc(myJourney.seatType)})</span>
          <span class="swap-arrow">⇄</span>
          <span><strong>${esc(btn.dataset.name)}</strong> · Seat ${esc(btn.dataset.seat)} (${esc(btn.dataset.type)})</span>
        </div>
      `;
      document.getElementById('req-note').value = '';
      reqDialog.showModal();
      return;
    }

    const rid = btn.dataset.id;
    if (action === 'view-pass') {
      const r = [...incoming, ...outgoing].find((x) => x.id === rid);
      if (r) openSwapPass(r);
      return;
    }
    if (action === 'accept') {
      const res = await api(`/api/v1/exchange-requests/${encodeURIComponent(rid)}/accept`, { method: 'POST', body: '{}' }, true);
      if (res.data.ok) {
        const unavailCount = res.data.result?.unavailableCount ?? res.data.unavailableIds?.length ?? 0;
        const extra = unavailCount ? ` ${unavailCount} competing request(s) marked unavailable.` : '';
        showToast(`Request accepted & seats locked.${extra}`, 'warning');
      } else showToast(res.data.error, 'error');
      await refreshAll();
    } else if (action === 'reject') {
      const res = await api(`/api/v1/exchange-requests/${encodeURIComponent(rid)}/reject`, { method: 'POST', body: '{}' }, true);
      if (res.data.ok) showToast('Request rejected.', 'info');
      else showToast(res.data.error, 'error');
      await refreshAll();
    } else if (action === 'withdraw') {
      const res = await api(`/api/v1/exchange-requests/${encodeURIComponent(rid)}/withdraw`, { method: 'POST', body: '{}' }, true);
      if (res.data.ok) showToast('Request withdrawn.', 'info');
      else showToast(res.data.error, 'error');
      await refreshAll();
    } else if (action === 'cancel') {
      const res = await api(`/api/v1/exchange-requests/${encodeURIComponent(rid)}/cancel`, { method: 'POST', body: '{}' }, true);
      if (res.data.ok) {
        const reopenedCount = res.data.result?.reopenedCount ?? res.data.reopenedIds?.length ?? 0;
        const reopened = reopenedCount ? ` ${reopenedCount} competing request(s) reopened.` : '';
        showToast(`Hold cancelled & locks released.${reopened}`, 'info');
      } else showToast(res.data.error, 'error');
      await refreshAll();
    } else if (action === 'confirm') {
      pendingConfirmId = rid;
      const r = [...incoming, ...outgoing].find((x) => x.id === rid);
      if (!r) return;
      document.getElementById('confirm-body').innerHTML = `
        <p>Both app-managed seat assignments will update atomically and locks will be released:</p>
        <div class="swap-visual" style="justify-content: space-between;">
          <div><strong>${esc(r.recipientName)}</strong><br><span class="muted">Seat ${esc(r.recipientSeatSnapshot)} → <strong>${esc(r.requesterSeatSnapshot)}</strong></span></div>
          <span class="swap-arrow">⇄</span>
          <div style="text-align: right;"><strong>${esc(r.requesterName)}</strong><br><span class="muted">Seat ${esc(r.requesterSeatSnapshot)} → <strong>${esc(r.recipientSeatSnapshot)}</strong></span></div>
        </div>
      `;
      confirmDialog.showModal();
    }
  });

  document.getElementById('close-pass-btn').addEventListener('click', () => document.getElementById('swap-pass-dialog').close());
  document.getElementById('close-request-btn').addEventListener('click', () => reqDialog.close());
  document.getElementById('cancel-request-btn').addEventListener('click', () => reqDialog.close());
  document.getElementById('send-request-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!pendingRequestTarget || !myJourney) return;
    const reason = document.getElementById('req-reason').value;
    const extraNote = document.getElementById('req-note').value.trim();
    const combinedNote = `[REASON: ${reason}] ${extraNote}`.trim();
    const res = await api('/api/v1/exchange-requests', {
      method: 'POST',
      body: JSON.stringify({
        requesterJourneyId: myJourney.id,
        recipientJourneyId: pendingRequestTarget,
        note: combinedNote,
      }),
    }, true);
    reqDialog.close();
    pendingRequestTarget = null;
    if (res.data.ok) {
      showToast('Exchange request sent.', 'success');
      switchAppTab('requests');
    } else showToast(res.data.error, 'error');
    await refreshAll();
  });

  document.getElementById('close-confirm-btn').addEventListener('click', () => confirmDialog.close());
  confirmDialog.addEventListener('close', async () => {
    const val = confirmDialog.returnValue;
    confirmDialog.returnValue = '';
    if (val === 'confirm' && pendingConfirmId) {
      const res = await api(`/api/v1/exchange-requests/${encodeURIComponent(pendingConfirmId)}/confirm`, { method: 'POST', body: '{}' }, true);
      if (res.data.ok) showToast('Seat swap confirmed atomically.', 'success');
      else showToast(res.data.error, 'error');
      await refreshAll();
    }
    pendingConfirmId = null;
  });

  connectRealtime();
  await refreshAll();
}

init();
