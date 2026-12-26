# Seatmate — Smart Public Transport Seat Exchange System

**Live Deployment:**
- **Passenger Portal:** https://seatmate-rd8n.onrender.com
- **Admin Operations Console:** https://seatmate-rd8n.onrender.com/admin
- **Health Check:** https://seatmate-rd8n.onrender.com/api/v1/health

A full-stack, real-world, multi-device seat exchange extension for bus and rail booking platforms. Built to satisfy the **Seatmate Backend PRD v1.0** with **Supabase (PostgreSQL)** as the authoritative backend (plus a local SQLite fallback), atomic row-level seat locking, real-time cross-device updates via Server-Sent Events (SSE), a mobile-responsive **Passenger Portal** (`/`), and a role-protected **Admin Operations Console** (`/admin`).

> **External Dependency Notice:** Until a real carrier/operator API is integrated, journeys and seat assignments are **app-managed records**. An exchange completed in Seatmate does not automatically modify a real railway/bus ticket.

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [File-by-File Breakdown](#2-file-by-file-breakdown)
3. [Database Schema & Invariants (`supabase/schema.sql`)](#3-database-schema--invariants-supabaseschemasql)
4. [Atomic RPC Functions & Concurrency Control](#4-atomic-rpc-functions--concurrency-control)
5. [Backend Server Walkthrough (`supabase_server.py`)](#5-backend-server-walkthrough-supabase_serverpy)
6. [Versioned REST API Reference (`/api/v1`)](#6-versioned-rest-api-reference-apiv1)
7. [Request Status Model & Transitions](#7-request-status-model--transitions)
8. [Frontend Walkthrough (Passenger Portal & Admin Console)](#8-frontend-walkthrough)
9. [Environment Configuration (`.env`)](#9-environment-configuration-env)
10. [Setup & Multi-Device Live Demo](#10-setup--multi-device-live-demo)
11. [Security & Reliability Notes](#11-security--reliability-notes)

---

## 1. Architecture Overview

```text
+-----------------------+      +-----------------------+      +-----------------------+
|   Laptop 1 (Browser)  |      |   Mobile (Browser)    |      |  Laptop 2 (Browser)   |
|   Passenger Portal    |      |   Passenger Portal    |      |  Admin Ops Console    |
|   GET /               |      |   GET /               |      |  GET /admin           |
+-----------+-----------+      +-----------+-----------+      +-----------+-----------+
            |                              |                              |
            +---------------+--------------+---------------+--------------+
                            |  HTTP JSON (/api/v1/*) + SSE (/api/v1/events)
                            v
               +----------------------------------------------+
               |  supabase_server.py  (Python 3, 0 pip deps)  |
               |  - ThreadingHTTPServer bound to 0.0.0.0:8080 |
               |  - Reads .env credentials server-side only   |
               |  - Broadcasts live SSE refresh events        |
               +----------------------+-----------------------+
                                      |  HTTPS (Auth + PostgREST + RPC)
                                      v
               +----------------------------------------------+
               |         Supabase (PostgreSQL + Auth)         |
               |  - Partial unique indexes (seat lock guard)  |
               |  - SELECT ... FOR UPDATE atomic RPCs         |
               |  - Row-Level Security (RLS) & Audit Events   |
               +----------------------------------------------+
```

**Why Supabase (PostgreSQL) instead of Firebase (Firestore)?**
- PostgreSQL natively enforces **partial unique indexes** (`WHERE status = 'active'`) so two concurrent `accept` calls cannot lock the same seat.
- Real ACID transactions with `SELECT ... FOR UPDATE` guarantee both seats swap together or neither does.
- Segment overlap math (`GREATEST(start_a, start_b) < LEAST(end_a, end_b)`) maps directly to relational SQL queries.

---

## 2. File-by-File Breakdown

| File | Role |
| :--- | :--- |
| `supabase_server.py` | **Primary backend server.** Zero external pip packages; proxies `/api/v1/*` to Supabase Auth, PostgREST, and PostgreSQL RPCs, and pushes live SSE events to all connected devices. |
| `supabase/schema.sql` | Idempotent PostgreSQL schema: tables, constraints, partial unique indexes, RLS policies, and the 3 atomic PL/pgSQL RPCs (`accept_exchange_request`, `cancel_exchange_request`, `confirm_exchange_request`). |
| `supabase/seed.sql` | Seeds 3 transit routes (`EXP-204`, `SH-12002`, `BUS-18`) with ordered stops and seat layouts. |
| `server.py` | Optional offline/local **SQLite (WAL mode)** fallback implementing the exact same `/api/v1` API contract (stores data in `data/seatmate.db`). |
| `index.html` | Semantic HTML for the **Passenger Portal** (`/`) including Create Account / Sign In views, ticket card, tabs (Matching Seats, My Requests, Coach Seat Map), and native `<dialog>` modals. |
| `styles.css` | Responsive styling (laptop + mobile) for the Passenger Portal, including `[hidden] { display: none !important; }` safety, route progress bar, seat tiles, status badges, and toasts. |
| `app.js` | Passenger Portal client controller: auth token persistence, `Idempotency-Key` generation for mutations, `/api/v1/*` calls, SSE + polling live sync, and safe HTML escaping (`esc()`). |
| `admin.html` | Semantic HTML for the **Admin Operations Console** (`/admin`) with staff login screen, sidebar navigation, KPI strip, lock table, searchable bookings, filterable requests, seat map date/route filters, and audit trail. |
| `admin.css` | Dark-sidebar operations dashboard styling for `/admin`. |
| `admin.js` | Admin console client controller: staff bearer auth in `sessionStorage`, live SSE updates, CSV export download, Force Unlock, journey removal, and clear-all action. |
| `.env.example` | Safe template showing required environment variables. (`.env` is gitignored.) |
| `.gitignore` | Prevents `.env`, `data/`, and Python cache files from ever being committed. |
| `test_e2e.py` | Full-stack automated E2E test suite verifying concurrency, duplicate seat prevention, idempotency, ownership checks, atomic swaps, and cleanup. |
| `render.yaml`, `Procfile`, `requirements.txt` | Render deployment configuration (zero external Python dependencies). |

---

## 3. Database Schema & Invariants (`supabase/schema.sql`)

| Lines / Section | Table | Key Columns & Purpose |
| :--- | :--- | :--- |
| `CREATE EXTENSION pgcrypto` | — | Enables `gen_random_uuid()` for UUID primary keys. |
| `users` | `users` | `id`, `auth_subject` (maps to `auth.users.id`), `email`, `display_name`, `role` (`passenger`, `admin`, `operator_service`), `status` (`active`, `suspended`), `created_at`. |
| `services` | `services` | `id` (e.g. `EXP-204`), `operator`, `transport_type` (`Train`/`Bus`), `ordered_stops` (JSONB array), `seat_layout` (JSONB array), `source` (`app_managed`/`operator_backed`). |
| `journeys` | `journeys` | `id`, `user_id`, `service_id`, `travel_date`, `from_stop_index`, `to_stop_index` (`CHECK (from_stop_index < to_stop_index)`), `preferred_seat_type`, `willing_to_exchange`, `booking_ref_token` (HMAC hash only, never raw PNR). |
| `seat_assignments` | `seat_assignments` | `journey_id` (PK), `service_id`, `travel_date`, `seat_number`, `seat_type`, `assignment_version` (optimistic version counter). **Invariant:** `UNIQUE (service_id, travel_date, seat_number)`. |
| `exchange_requests` | `exchange_requests` | `requester_journey_id`, `recipient_journey_id` (`CHECK <>`), seat/type snapshots at request time, `status`, `note`, `resolution_reason`, `requested_at`, `expires_at`, `completed_at`. **Invariants:** partial unique indexes `uq_active_accepted_requester` and `uq_active_accepted_recipient` (`WHERE status = 'accepted'`). |
| `seat_locks` | `seat_locks` | `request_id`, `service_id`, `travel_date`, `locked_seat`, `journey_id`, `status` (`active`/`released`/`expired`/`consumed`), `expires_at`. **Invariant:** `uq_active_seat_lock` ensures **at most one active lock per seat per service & date**. |
| `request_status_history` | `request_status_history` | Append-only transition log (`from_status` → `to_status`, `actor_id`, `reason`, `created_at`). |
| `audit_events` | `audit_events` | Security/ops audit log (`actor_id`, `action`, `entity_id`, `correlation_id`, `safe_metadata` JSONB — secrets and raw PNRs excluded). |
| `idempotency_keys` | `idempotency_keys` | Caches mutation responses keyed by `(user_id, idem_key, method, path)` so retries never duplicate work. |

Row-Level Security (`ALTER TABLE ... ENABLE ROW LEVEL SECURITY`) is enabled on core tables, with `DROP POLICY IF EXISTS` before each `CREATE POLICY` so `schema.sql` can be safely re-run.

---

## 4. Atomic RPC Functions & Concurrency Control

All three sensitive transitions run inside PostgreSQL `SECURITY DEFINER` PL/pgSQL functions using **row-level locking (`SELECT ... FOR UPDATE`)**:

1. **`accept_exchange_request(p_request_id, p_actor_user_id, p_lock_minutes)`**
   - Locks the request row (`FOR UPDATE`) and confirms `status = 'pending'`.
   - Verifies the caller owns `recipient_journey_id`.
   - Locks **both** `seat_assignments` rows (`FOR UPDATE`) and confirms seat numbers still match the request snapshots.
   - Inserts **two active rows** into `seat_locks`. If a competing transaction already locked either seat, `uq_active_seat_lock` immediately raises a unique violation (`23505`) and rolls back.
   - Updates the request to `accepted` with an expiry timestamp (`NOW() + 15 minutes`).
   - Marks all other `pending` competing requests touching either journey as **`unavailable`** (eligible to reopen if cancelled/expired).
   - Appends a `pending → accepted` row to `request_status_history`.

2. **`cancel_exchange_request(p_request_id, p_actor_user_id)`**
   - Locks the request row and verifies `status = 'accepted'` and caller is a participant.
   - Marks both active rows in `seat_locks` as `released`.
   - Sets request status to `cancelled`.
   - Reopens competing `unavailable` requests back to `pending` when neither of their journeys holds an active lock.
   - Logs `accepted → cancelled` in `request_status_history`.

3. **`confirm_exchange_request(p_request_id, p_actor_user_id)`**
   - Locks the request row (`status = 'accepted'`) and both `seat_assignments` rows.
   - Performs a **3-step atomic seat swap** using a temporary UUID seat label (`__SWAP_TMP__...`) so the `UNIQUE (service_id, travel_date, seat_number)` constraint is never violated mid-transaction.
   - Increments `assignment_version` on both rows.
   - Marks both `seat_locks` rows as `consumed`, sets `willing_to_exchange = FALSE`, and updates the request to `completed` with `completed_at = NOW()`.
   - Logs `accepted → completed` in `request_status_history`.

---

## 5. Backend Server Walkthrough (`supabase_server.py`)

- **`load_dotenv(path)`**: Reads `.env` manually with zero external packages and populates `os.environ` without overwriting existing OS environment variables.
- **`tokenize_booking_ref(ref)`**: Produces an HMAC-SHA256 hex digest using `BOOKING_REF_PEPPER` so raw PNRs/booking references are never stored or returned in API responses or logs.
- **`sb_request(method, path, body, ...)`**: Centralized HTTP helper using Python stdlib `urllib.request` to call Supabase Auth (`/auth/v1/*`), PostgREST (`/rest/v1/*`), and RPCs (`/rest/v1/rpc/*`). Uses `SUPABASE_SERVICE_ROLE_KEY` server-side only.
- **`get_auth_user(auth_header)`**: Validates Bearer tokens either against the in-memory admin session set (`admin_tokens`) or against Supabase Auth (`/auth/v1/user`) and resolves the corresponding row in `public.users`.
- **`segments_overlap(a_from, a_to, b_from, b_to)`**: Implements the PRD overlap rule: `max(a_from, b_from) < min(a_to, b_to)`.
- **`eval_pref(...)`**: Scores preference compatibility as `mutual` (100), `one-way` (75), `reverse` (50), or `none` (0).
- **`handle_sse()` & `broadcast()`**: Maintains connected Server-Sent Event queues (`GET /api/v1/events`) so whenever any device creates a booking, sends/accepts/cancels/confirms a request, or performs an admin override, all other laptops and phones receive a `state_changed` event immediately.
- **HTTP Handlers**:
  - `do_GET`: Health check, services list, `/me`, `/me/journeys`, `/journeys/{id}/matches`, `/services/{id}/seat-map`, `/exchange-requests`, `/exchange-requests/{id}`, `/admin/overview`, `/admin/export.csv`, and static HTML/CSS/JS files.
  - `do_PATCH`: Updates journey seat preference and opt-in status (scoped to `user_id`).
  - `do_POST`: Auth signup/login/logout, admin login, journey registration, request creation, RPC-backed `accept`/`cancel`/`confirm`, `reject`/`withdraw`, admin `locks/{id}/release`, and `clear-all`.
  - `do_DELETE`: Admin journey deletion (blocked if the journey currently holds an active seat lock).

---

## 6. Versioned REST API Reference (`/api/v1`)

| Method | Route | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/health` | Public | Returns `{ ok: true, backend: "supabase", time }`. |
| `GET` | `/api/v1/services` | Public | Lists available bus/train services, stops, and seat types. |
| `GET` | `/api/v1/events` | Public | Server-Sent Events stream for real-time updates. |
| `POST` | `/api/v1/auth/register` | Public | Creates Supabase Auth user + `public.users` profile. |
| `POST` | `/api/v1/auth/login` | Public | Signs in with email/password; returns JWT token. |
| `POST` | `/api/v1/auth/logout` | Bearer | Logs out current session (clears admin token if staff). |
| `GET` | `/api/v1/me` | Bearer | Returns signed-in user profile. |
| `GET` | `/api/v1/me/journeys` | Bearer | Lists signed-in user's journeys and current seat assignments. |
| `POST` | `/api/v1/journeys` | Bearer | Registers an app-managed journey + seat assignment (`409` on duplicate seat). |
| `PATCH` | `/api/v1/journeys/{id}/preference` | Owner | Updates preferred seat type / opt-in toggle. |
| `GET` | `/api/v1/journeys/{id}/matches` | Owner | Finds eligible co-passengers (same service/date, overlap, willing, compatible pref). |
| `GET` | `/api/v1/services/{id}/seat-map?travelDate=` | Bearer | Returns coach seat occupancy and lock state for a service & date. |
| `POST` | `/api/v1/exchange-requests` | Bearer | Creates a `pending` exchange request. |
| `GET` | `/api/v1/exchange-requests?direction=incoming\|outgoing` | Bearer | Lists incoming/outgoing requests for signed-in user. |
| `GET` | `/api/v1/exchange-requests/{id}` | Bearer | Returns request details and full `history`. |
| `POST` | `/api/v1/exchange-requests/{id}/accept` | Recipient | Runs `accept_exchange_request` RPC (locks both seats, marks rivals `unavailable`). |
| `POST` | `/api/v1/exchange-requests/{id}/reject` | Recipient | Declines a `pending` request. |
| `POST` | `/api/v1/exchange-requests/{id}/withdraw` | Requester | Withdraws an owned `pending` request. |
| `POST` | `/api/v1/exchange-requests/{id}/cancel` | Participant | Runs `cancel_exchange_request` RPC (releases locks, reopens rivals). |
| `POST` | `/api/v1/exchange-requests/{id}/confirm` | Participant | Runs `confirm_exchange_request` RPC (atomic 3-step swap). |
| `POST` | `/api/v1/admin/login` | Public | Staff sign-in using `ADMIN_EMAIL` / `ADMIN_PASSWORD`. |
| `GET` | `/api/v1/admin/overview` | Admin | Full summary KPIs, journeys, requests, active locks, audit events. |
| `POST` | `/api/v1/admin/locks/{requestId}/release` | Admin | Releases active locks for an accepted request & reopens eligible rivals. |
| `DELETE` | `/api/v1/admin/journeys/{id}` | Admin | Deletes an unlocked journey record. |
| `GET` | `/api/v1/admin/export.csv` | Admin | Downloads all journeys as CSV. |
| `POST` | `/api/v1/admin/clear-all` | Admin | Clears all journeys, requests, locks, and history. |

---

## 7. Request Status Model & Transitions

```text
pending
  ├── accept (atomic lock) ──► accepted
  │                               ├── confirm (atomic swap) ──► completed
  │                               ├── cancel (release locks) ──► cancelled  [reopens unavailable → pending]
  │                               ├── TTL expiry (release)   ──► expired    [reopens unavailable → pending]
  │                               └── mismatch/error         ──► failed
  ├── reject (recipient)   ──► rejected
  ├── withdraw (requester) ──► withdrawn
  └── rival accepted       ──► unavailable ──► pending (if rival cancels/expires)
```

---

## 8. Frontend Walkthrough

### Passenger Portal (`index.html`, `styles.css`, `app.js`)
- **Auth View (`#auth-view`)**: Supports **Create Account** (creates auth user + registers initial confirmed seat in one flow) and **Sign In** (email/password).
- **Dashboard (`#app-view`)**: Displays active journey metadata, `App-managed record (vN)` label, current seat, live preference selector, opt-in toggle, and visual route-stop progress bar.
- **Confirmation Banner (`#confirmation-banner`)**: Appears automatically whenever an exchange involving the passenger is `accepted` (locked), with **Cancel & Release** and **Confirm Final Swap** buttons.
- **Tabs**:
  - **Matching Seats**: Lists compatible co-passengers with a **Mutual match only** filter and **Request Swap** modal.
  - **My Requests**: Side-by-side Incoming and Sent lists with live status badges (`Pending`, `Accepted · Locked`, `Unavailable`, `Rejected`, `Withdrawn`, `Cancelled`, `Expired`, `Completed`).
  - **Coach Seat Map**: Color-coded seat grid showing `Your Seat`, `Open`, `Locked`, `Closed`, and `Unlisted`.
- **Realtime**: Uses `EventSource('/api/v1/events')` plus a 5-second visibility-aware polling fallback for mobile browsers.
- **XSS Safety**: Every dynamic value inserted into HTML is escaped via `esc()`.

### Admin Operations Console (`admin.html`, `admin.css`, `admin.js`)
- **Staff Login (`#admin-login-view`)**: Authenticates via `/api/v1/admin/login` and stores the token in `sessionStorage` (cleared when tab closes).
- **Layout Fix**: `[hidden] { display: none !important; }` ensures the login view and dashboard layout never overlap.
- **Sections**:
  1. **Overview & Active Locks**: Active `seat_locks` table with **Release Lock** override + latest 10 audit events.
  2. **Bookings**: Searchable table of all journeys, assignment versions (`v1`, `v2`, ...), lock status, and **Remove** button.
  3. **Requests & Conflicts**: Filter by status (`All`, `Pending`, `Accepted`, `Unavailable (Locked)`, `Rejected`, `Withdrawn`, `Expired`, `Completed`, `Cancelled`).
  4. **Coach Seat Maps**: Filter by **Service** AND **Travel Date** to inspect live seat allocation.
  5. **Audit Log**: Full correlation-ID-tagged chronological trail.
- **Actions**: **Export CSV** and **Clear Records**.

---

## 9. Environment Configuration (`.env`)

Copy `.env.example` to `.env` (never commit `.env`!):

```env
SUPABASE_URL=https://<your-project-ref>.supabase.co
SUPABASE_ANON_KEY=<your-publishable-or-anon-key>
SUPABASE_SERVICE_ROLE_KEY=<your-secret-or-service-role-key>

ADMIN_EMAIL=admin@seatmate.local
ADMIN_PASSWORD=<strong-password>
BOOKING_REF_PEPPER=<random-secret>
PORT=8080
```

---

## 10. Setup & Multi-Device Live Demo

### First-Time Supabase Setup
1. Open your Supabase project → **SQL Editor → New Query**.
2. Paste and run **`supabase/schema.sql`**.
3. Open another **New Query** tab, paste and run **`supabase/seed.sql`**.
4. Go to **Authentication → Providers → Email** and disable **Confirm email** (so new demo accounts sign in immediately).
5. Fill in `.env` with your 3 Supabase values from **Project Settings → API Keys**.

### Running the Server
```powershell
python supabase_server.py
```

*(Optional offline SQLite mode: `python server.py`)*

### Connecting 2 Laptops + Mobile Phone
Connect all devices to the **same Wi-Fi or mobile hotspot**, then open the LAN URL printed in the terminal (e.g. `http://10.x.x.x:8080`):
- **Laptop 1:** Passenger Portal — register e.g. Seat `25` (`Window`, prefers `Aisle`) on `EXP-204`.
- **Mobile Phone:** Passenger Portal — register e.g. Seat `12` (`Aisle`, prefers `Window`) on `EXP-204`, request Seat `25`.
- **Laptop 2:** Either a 3rd passenger (Seat `8`, also requests Seat `25` to demonstrate the multi-request conflict) **or** open `/admin` to monitor locks, `unavailable` status, and audit events live.

> **Windows Firewall:** If another device cannot reach port `8080`, allow inbound TCP `8080` for Python on Private networks in Windows Defender Firewall.

---

## 11. Security & Reliability Notes

- **Secrets isolation:** `.env` and `data/` are excluded via `.gitignore`; `SUPABASE_SERVICE_ROLE_KEY` is used strictly in `supabase_server.py` and never sent to browsers.
- **No raw PNRs logged/exposed:** Booking references are HMAC-SHA256 tokenized before storage (`booking_ref_token`).
- **Database-enforced invariants:** Duplicate seat ownership and duplicate active seat locks are impossible even under simultaneous concurrent requests.
- **Idempotency & Tracing:** Frontend sends `Idempotency-Key` headers on exchange mutations; every server response includes an `X-Correlation-Id`.
- **Backups:** Supabase Free Plan does not include automatic backups. Use **Export CSV** in `/admin` for snapshots, or upgrade to a paid plan before storing real passenger data.
