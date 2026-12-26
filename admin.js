/**
 * Seatmate Operations Console (`admin.js`)
 * Connects to the role-protected /api/v1/admin/* APIs.
 */

const TOKEN_KEY = 'seatmate_admin_token';
let token = sessionStorage.getItem(TOKEN_KEY) || '';
let overview = null;
let eventSource = null;

function esc(v) {
  return String(v ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function fmtTime(iso) {
  try { return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }); }
  catch { return ''; }
}

function toast(msg, type = 'info') {
  const el = document.createElement('div');
  el.className = `toast is-${type}`;
  el.textContent = msg;
  document.getElementById('toast-region').appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    ...opts,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(opts.headers || {}),
    },
  });
  const data = await res.json().catch(() => ({ ok: false, error: 'Request failed' }));
  return { status: res.status, data };
}

function setLive(ok) {
  const el = document.getElementById('admin-live-badge');
  el.classList.toggle('is-offline', !ok);
  el.innerHTML = `<i class="dot"></i> ${ok ? 'Live' : 'Reconnecting'}`;
}

function connectSSE() {
  if (eventSource) eventSource.close();
  try {
    eventSource = new EventSource('/api/v1/events');
    eventSource.onopen = () => setLive(true);
    eventSource.onmessage = () => { if (token) refresh(); };
    eventSource.onerror = () => setLive(false);
  } catch { setLive(false); }
}

function switchSection(name) {
  const titles = {
    overview: ['Overview & Active Locks', 'Real-time /api/v1 operations across all services.'],
    bookings: ['Confirmed Journeys', 'Inspect app-managed journeys, assignment versions, and opt-in status.'],
    requests: ['Exchange Requests & Conflicts', 'All request statuses including unavailable and reopened transitions.'],
    maps: ['Coach Seat Maps', 'Live occupancy and active row-level seat locks.'],
    audit: ['Audit Trail', 'Correlation-ID traced audit events with booking references redacted.'],
  };
  document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('is-active', b.dataset.section === name));
  document.querySelectorAll('.section-panel').forEach((p) => (p.hidden = p.id !== `sec-${name}`));
  document.getElementById('section-title').textContent = titles[name][0];
  document.getElementById('section-sub').textContent = titles[name][1];
}

async function refresh() {
  if (!token) {
    document.getElementById('admin-login-view').hidden = false;
    document.getElementById('admin-app-view').hidden = true;
    return;
  }
  const { status, data } = await api('/api/v1/admin/overview');
  if (status === 401 || status === 403 || !data.ok) {
    token = '';
    sessionStorage.removeItem(TOKEN_KEY);
    document.getElementById('admin-login-view').hidden = false;
    document.getElementById('admin-app-view').hidden = true;
    return;
  }
  overview = data;
  document.getElementById('admin-login-view').hidden = true;
  document.getElementById('admin-app-view').hidden = false;
  render();
}

function render() {
  const s = overview.summary;
  document.getElementById('kpi-bookings').textContent = String(s.totalJourneys);
  document.getElementById('kpi-willing').textContent = String(s.willingCount);
  document.getElementById('kpi-locks').textContent = String(s.activeLocks);
  document.getElementById('kpi-pending').textContent = String(s.requests.pending || 0);
  document.getElementById('kpi-conflicts').textContent = String(s.requests.unavailable || 0);
  document.getElementById('kpi-completed').textContent = String(s.requests.completed || 0);
  document.getElementById('pill-bookings').textContent = String(s.totalJourneys);
  document.getElementById('pill-requests').textContent = String(overview.requests.length);

  const intBadge = document.getElementById('integrity-badge');
  if (s.integrity.ok) {
    intBadge.classList.remove('is-bad');
    intBadge.textContent = `0 Duplicates · ${s.integrity.totalSeatsAssigned} Seats`;
  } else {
    intBadge.classList.add('is-bad');
    intBadge.textContent = `${s.integrity.duplicateSeats + s.integrity.duplicateLocks} Integrity Alert`;
  }

  renderLocks();
  renderBookings();
  renderRequests();
  renderMaps();
  renderEvents();
}

function renderLocks() {
  const wrap = document.getElementById('admin-locks-wrap');
  if (!overview.seatLocks.length) {
    wrap.innerHTML = `<div class="empty">No active seat locks.</div>`;
    return;
  }
  wrap.innerHTML = `
    <div class="table-wrap">
      <table class="data-table">
        <thead><tr><th>Lock Key</th><th>Seat</th><th>Request</th><th>Expires</th><th>Action</th></tr></thead>
        <tbody>
          ${overview.seatLocks.map((l) => `
            <tr>
              <td><code>${esc(l.key)}</code></td>
              <td><strong>${esc(l.lockedSeat)}</strong></td>
              <td><code>${esc(l.requestId)}</code></td>
              <td>${esc(fmtTime(l.expiry))}</td>
              <td><button type="button" class="btn btn-danger-outline btn-sm" data-unlock="${esc(l.requestId)}">Release Lock</button></td>
            </tr>
          `).join('')}
        </tbody>
      </table>
    </div>
  `;
}

function renderBookings() {
  const q = document.getElementById('booking-search').value.trim().toLowerCase();
  const list = overview.journeys.filter((j) =>
    !q || [j.id, j.displayName, j.serviceId, j.seatNumber, j.fromStopName, j.toStopName].join(' ').toLowerCase().includes(q)
  );
  const wrap = document.getElementById('admin-bookings-wrap');
  if (!list.length) {
    wrap.innerHTML = `<div class="empty">No journeys registered.</div>`;
    return;
  }
  wrap.innerHTML = `
    <table class="data-table">
      <thead><tr><th>Journey ID</th><th>Passenger</th><th>Service</th><th>Date</th><th>Segment</th><th>Seat</th><th>Ver</th><th>Status</th><th>Action</th></tr></thead>
      <tbody>
        ${list.map((j) => `
          <tr>
            <td><code>${esc(j.id)}</code></td>
            <td><strong>${esc(j.displayName)}</strong></td>
            <td>${esc(j.serviceId)}</td>
            <td>${esc(j.travelDate)}</td>
            <td>${esc(j.fromStopName)} → ${esc(j.toStopName)}</td>
            <td><strong>${esc(j.seatNumber)}</strong> (${esc(j.seatType)})</td>
            <td>v${esc(j.assignmentVersion)}</td>
            <td>${j.isLocked ? '<span class="badge b-warn">Locked</span>' : j.willingToExchange ? '<span class="badge b-ok">Open</span>' : '<span class="badge b-muted">Closed</span>'}</td>
            <td><button type="button" class="btn btn-danger-outline btn-sm" data-del="${esc(j.id)}" ${j.isLocked ? 'disabled' : ''}>Remove</button></td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;
}

function renderRequests() {
  const filter = document.getElementById('request-filter').value;
  const list = overview.requests.filter((r) => {
    if (filter === 'all') return true;
    if (filter === 'autoRejected') return r.status === 'unavailable';
    return r.status === filter;
  });
  const wrap = document.getElementById('admin-requests-wrap');
  if (!list.length) {
    wrap.innerHTML = `<div class="empty">No requests match this filter.</div>`;
    return;
  }
  const bCls = (st) => ({ completed: 'b-ok', accepted: 'b-warn', pending: 'b-info', rejected: 'b-bad', unavailable: 'b-bad', failed: 'b-bad' }[st] || 'b-muted');
  wrap.innerHTML = `
    <table class="data-table">
      <thead><tr><th>Request</th><th>Service</th><th>From → To</th><th>Swap</th><th>Status</th><th>Reason</th><th>Action</th></tr></thead>
      <tbody>
        ${list.map((r) => `
          <tr>
            <td><code>${esc(r.id)}</code><div class="sub">${esc(fmtTime(r.requestedAt))}</div></td>
            <td>${esc(r.serviceId)}<div class="sub">${esc(r.travelDate)}</div></td>
            <td>${esc(r.requesterName)} → ${esc(r.recipientName)}</td>
            <td><strong>${esc(r.requesterSeatSnapshot)}</strong> ⇄ <strong>${esc(r.recipientSeatSnapshot)}</strong></td>
            <td><span class="badge ${bCls(r.status)}">${esc(r.status)}</span></td>
            <td>${esc(r.resolutionReason || r.note || '—')}</td>
            <td>${r.status === 'accepted' ? `<button type="button" class="btn btn-danger-outline btn-sm" data-unlock="${esc(r.id)}">Release</button>` : '—'}</td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;
}

function renderMaps() {
  const sel = document.getElementById('map-route-select');
  const dateInput = document.getElementById('map-date-input');
  if (!sel.options.length) {
    sel.innerHTML = overview.services.map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join('');
  }
  const code = sel.value || overview.services[0]?.id;
  const dateFilter = dateInput ? dateInput.value : '';
  const svc = overview.services.find((s) => s.id === code);
  if (!svc) return;
  const bySeat = new Map(
    overview.journeys
      .filter((j) => j.serviceId === code && (!dateFilter || j.travelDate === dateFilter))
      .map((j) => [j.seatNumber.toUpperCase(), j])
  );
  document.getElementById('admin-coach-grid').innerHTML = svc.seatLayout.map((seat) => {
    const occ = bySeat.get(seat.number.toUpperCase());
    const cls = !occ ? '' : occ.isLocked ? 'is-locked' : occ.willingToExchange ? 'is-open' : 'is-closed';
    const label = !occ ? 'Unlisted' : occ.isLocked ? 'Locked' : occ.willingToExchange ? 'Open' : 'Closed';
    return `
      <div class="seat-tile ${cls}">
        <div class="seat-top"><span>${esc(seat.number)}</span><span class="seat-sub">${esc(label)}</span></div>
        <div class="seat-sub">${esc(occ ? occ.seatType : seat.type)}</div>
        <div class="seat-occ">${occ ? esc(occ.displayName) : '—'}</div>
      </div>
    `;
  }).join('');
}

function renderEvents() {
  const html = (items) => {
    if (!items.length) return `<li class="empty">No audit events recorded yet.</li>`;
    return items.map((ev) => `
      <li class="event-item">
        <div class="event-head">
          <span class="ev-tag ${esc(ev.action)}">${esc(ev.action)}</span>
          <span class="sub">${esc(ev.correlationId)} · ${esc(fmtTime(ev.timestamp))}</span>
        </div>
        <div>Entity: <code>${esc(ev.entityId)}</code> ${ev.metadata && Object.keys(ev.metadata).length ? esc(JSON.stringify(ev.metadata)) : ''}</div>
      </li>
    `).join('');
  };
  document.getElementById('overview-events').innerHTML = html(overview.auditEvents.slice(0, 10));
  document.getElementById('admin-audit-list').innerHTML = html(overview.auditEvents);
}

function init() {
  document.getElementById('admin-login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const err = document.getElementById('admin-login-error');
    err.hidden = true;
    const { data } = await api('/api/v1/admin/login', {
      method: 'POST',
      body: JSON.stringify({
        email: document.getElementById('admin-email').value.trim(),
        password: document.getElementById('admin-password').value,
      }),
    });
    if (!data.ok) {
      err.textContent = data.error || 'Invalid credentials.';
      err.hidden = false;
      return;
    }
    token = data.token;
    sessionStorage.setItem(TOKEN_KEY, token);
    connectSSE();
    await refresh();
  });

  document.getElementById('admin-logout-btn').addEventListener('click', async () => {
    await api('/api/v1/auth/logout', { method: 'POST' });
    token = '';
    sessionStorage.removeItem(TOKEN_KEY);
    if (eventSource) eventSource.close();
    await refresh();
  });

  document.querySelectorAll('.nav-item').forEach((b) => b.addEventListener('click', () => switchSection(b.dataset.section)));
  document.getElementById('booking-search').addEventListener('input', () => { if (overview) renderBookings(); });
  document.getElementById('request-filter').addEventListener('change', () => { if (overview) renderRequests(); });
  document.getElementById('map-route-select').addEventListener('change', () => { if (overview) renderMaps(); });
  document.getElementById('map-date-input').addEventListener('change', () => { if (overview) renderMaps(); });

  document.getElementById('export-csv-btn').addEventListener('click', async () => {
    const res = await fetch('/api/v1/admin/export.csv', { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) return toast('Export failed.', 'err');
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement('a');
    a.href = url; a.download = 'seatmate-journeys.csv'; a.click();
    URL.revokeObjectURL(url);
  });

  document.getElementById('clear-all-btn').addEventListener('click', async () => {
    if (!confirm('Clear all journeys, requests, and seat locks?')) return;
    const { data } = await api('/api/v1/admin/clear-all', { method: 'POST', body: '{}' });
    if (data.ok) toast('All records cleared.', 'ok');
    else toast(data.error, 'err');
    await refresh();
  });

  document.querySelector('.main').addEventListener('click', async (e) => {
    const unlockBtn = e.target.closest('button[data-unlock]');
    if (unlockBtn) {
      const { data } = await api(`/api/v1/admin/locks/${encodeURIComponent(unlockBtn.dataset.unlock)}/release`, { method: 'POST', body: '{}' });
      if (data.ok) toast(`Lock released.${data.reopenedIds?.length ? ` ${data.reopenedIds.length} request(s) reopened.` : ''}`, 'ok');
      else toast(data.error, 'err');
      await refresh();
      return;
    }
    const delBtn = e.target.closest('button[data-del]');
    if (delBtn) {
      const { data } = await api(`/api/v1/admin/journeys/${encodeURIComponent(delBtn.dataset.del)}`, { method: 'DELETE' });
      if (data.ok) toast('Journey removed.', 'ok');
      else toast(data.error, 'err');
      await refresh();
    }
  });

  if (token) connectSSE();
  refresh();
}

init();
