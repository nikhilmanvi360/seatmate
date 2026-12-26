-- =============================================================================
-- Seatmate Backend PRD v1.0 — Production Supabase (PostgreSQL) Schema
-- Run this directly in the Supabase SQL Editor.
-- Enforces zero duplicate active locks and atomic two-seat swaps at the DB layer.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Users (linked to Supabase Auth via auth_subject / auth.users.id)
CREATE TABLE IF NOT EXISTS users (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  auth_subject TEXT UNIQUE NOT NULL,
  email TEXT UNIQUE NOT NULL,
  display_name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'passenger' CHECK (role IN ('passenger', 'admin', 'operator_service')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Services (app-managed or operator-synced routes with ordered stops)
CREATE TABLE IF NOT EXISTS services (
  id TEXT PRIMARY KEY,
  operator TEXT NOT NULL,
  transport_type TEXT NOT NULL CHECK (transport_type IN ('Train', 'Bus')),
  service_number TEXT NOT NULL,
  name TEXT NOT NULL,
  ordered_stops JSONB NOT NULL,     -- ["Central Station", "Oakridge", ...]
  seat_layout JSONB NOT NULL,       -- [{"number": "25", "type": "Window"}, ...]
  source TEXT NOT NULL DEFAULT 'app_managed' CHECK (source IN ('app_managed', 'operator_backed')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Journeys (booking_ref_hash stores a one-way token; never store raw PNR in logs/APIs)
CREATE TABLE IF NOT EXISTS journeys (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  service_id TEXT NOT NULL REFERENCES services(id),
  travel_date DATE NOT NULL,
  from_stop_index INT NOT NULL CHECK (from_stop_index >= 0),
  to_stop_index INT NOT NULL,
  from_stop_name TEXT NOT NULL,
  to_stop_name TEXT NOT NULL,
  preferred_seat_type TEXT NOT NULL CHECK (preferred_seat_type IN ('Window', 'Aisle', 'Front', 'Lower Berth', 'Upper Berth')),
  willing_to_exchange BOOLEAN NOT NULL DEFAULT TRUE,
  booking_ref_token TEXT,           -- Encrypted/tokenized booking ref; excluded from routine APIs
  source TEXT NOT NULL DEFAULT 'app_managed' CHECK (source IN ('app_managed', 'operator_backed')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT valid_stop_order CHECK (from_stop_index < to_stop_index)
);

CREATE INDEX IF NOT EXISTS idx_journeys_match
  ON journeys (service_id, travel_date, willing_to_exchange);

-- 4. Seat Assignments (optimistic concurrency via assignment_version)
CREATE TABLE IF NOT EXISTS seat_assignments (
  journey_id UUID PRIMARY KEY REFERENCES journeys(id) ON DELETE CASCADE,
  service_id TEXT NOT NULL REFERENCES services(id),
  travel_date DATE NOT NULL,
  seat_number TEXT NOT NULL,
  seat_type TEXT NOT NULL CHECK (seat_type IN ('Window', 'Aisle', 'Front', 'Lower Berth', 'Upper Berth')),
  assignment_version INT NOT NULL DEFAULT 1,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  -- DB INVARIANT: A seat can belong to at most ONE journey on a given service + date
  CONSTRAINT unique_seat_per_service_date UNIQUE (service_id, travel_date, seat_number)
);

-- 5. Exchange Requests (full PRD Section 8 status model)
CREATE TABLE IF NOT EXISTS exchange_requests (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  service_id TEXT NOT NULL REFERENCES services(id),
  travel_date DATE NOT NULL,
  requester_journey_id UUID NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
  recipient_journey_id UUID NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
  requester_seat_snapshot TEXT NOT NULL,
  requester_type_snapshot TEXT NOT NULL,
  recipient_seat_snapshot TEXT NOT NULL,
  recipient_type_snapshot TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (
    status IN ('pending', 'accepted', 'rejected', 'unavailable', 'withdrawn', 'cancelled', 'expired', 'completed', 'failed')
  ),
  note TEXT NOT NULL DEFAULT '',
  resolution_reason TEXT NOT NULL DEFAULT '',
  requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  expires_at TIMESTAMPTZ,
  completed_at TIMESTAMPTZ,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT no_self_exchange CHECK (requester_journey_id <> recipient_journey_id)
);

-- DB INVARIANT: At most ONE active accepted exchange per journey (either side)
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_accepted_requester
  ON exchange_requests (requester_journey_id) WHERE status = 'accepted';
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_accepted_recipient
  ON exchange_requests (recipient_journey_id) WHERE status = 'accepted';

-- 6. Seat Locks (authoritative row-level lock table)
CREATE TABLE IF NOT EXISTS seat_locks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  request_id UUID NOT NULL REFERENCES exchange_requests(id) ON DELETE CASCADE,
  service_id TEXT NOT NULL REFERENCES services(id),
  travel_date DATE NOT NULL,
  locked_seat TEXT NOT NULL,
  journey_id UUID NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired', 'consumed')),
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- DB INVARIANT: A seat can have AT MOST ONE active lock per service + date
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_seat_lock
  ON seat_locks (service_id, travel_date, locked_seat) WHERE status = 'active';

-- 7. Request Status History (BE10)
CREATE TABLE IF NOT EXISTS request_status_history (
  id BIGSERIAL PRIMARY KEY,
  request_id UUID NOT NULL REFERENCES exchange_requests(id) ON DELETE CASCADE,
  from_status TEXT,
  to_status TEXT NOT NULL,
  actor_id UUID REFERENCES users(id),
  reason TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. Audit Events (BE10 + Security Section 9)
CREATE TABLE IF NOT EXISTS audit_events (
  id BIGSERIAL PRIMARY KEY,
  actor_id UUID REFERENCES users(id),
  action TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  correlation_id TEXT NOT NULL,
  safe_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. Idempotency Keys (Section 6 & 9)
CREATE TABLE IF NOT EXISTS idempotency_keys (
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  idem_key TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  status_code INT NOT NULL,
  response_body JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (user_id, idem_key, method, path)
);

-- =============================================================================
-- Atomic PL/pgSQL Functions (Row-Level Locks: SELECT ... FOR UPDATE)
-- =============================================================================

CREATE OR REPLACE FUNCTION accept_exchange_request(
  p_request_id UUID,
  p_actor_user_id UUID,
  p_lock_minutes INT DEFAULT 15
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
  v_req exchange_requests%ROWTYPE;
  v_rec_journey journeys%ROWTYPE;
  v_req_journey journeys%ROWTYPE;
  v_rec_seat seat_assignments%ROWTYPE;
  v_req_seat seat_assignments%ROWTYPE;
  v_expires TIMESTAMPTZ := NOW() + make_interval(mins => p_lock_minutes);
  v_unavail_count INT := 0;
BEGIN
  SELECT * INTO v_req FROM exchange_requests WHERE id = p_request_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Exchange request not found' USING ERRCODE = 'P0002';
  END IF;
  IF v_req.status <> 'pending' THEN
    RAISE EXCEPTION 'Request is not pending (status: %)', v_req.status USING ERRCODE = '23505';
  END IF;

  SELECT * INTO v_rec_journey FROM journeys WHERE id = v_req.recipient_journey_id;
  SELECT * INTO v_req_journey FROM journeys WHERE id = v_req.requester_journey_id;

  IF v_rec_journey.user_id <> p_actor_user_id THEN
    RAISE EXCEPTION 'Forbidden: only the recipient can accept this request' USING ERRCODE = '42501';
  END IF;

  -- Lock both seat assignment rows in consistent order to prevent deadlocks
  SELECT * INTO v_rec_seat FROM seat_assignments WHERE journey_id = v_req.recipient_journey_id FOR UPDATE;
  SELECT * INTO v_req_seat FROM seat_assignments WHERE journey_id = v_req.requester_journey_id FOR UPDATE;

  IF v_rec_seat.seat_number <> v_req.recipient_seat_snapshot
     OR v_req_seat.seat_number <> v_req.requester_seat_snapshot THEN
    UPDATE exchange_requests SET status = 'failed', resolution_reason = 'Seat changed since request creation', updated_at = NOW()
    WHERE id = p_request_id;
    RAISE EXCEPTION 'Seat assignment changed since request was created' USING ERRCODE = '40001';
  END IF;

  -- Acquire atomic locks (enforced by uq_active_seat_lock)
  INSERT INTO seat_locks (request_id, service_id, travel_date, locked_seat, journey_id, expires_at)
  VALUES
    (p_request_id, v_req.service_id, v_req.travel_date, v_rec_seat.seat_number, v_rec_seat.journey_id, v_expires),
    (p_request_id, v_req.service_id, v_req.travel_date, v_req_seat.seat_number, v_req_seat.journey_id, v_expires);

  UPDATE exchange_requests
  SET status = 'accepted',
      expires_at = v_expires,
      resolution_reason = 'Accepted and seats locked pending final confirmation.',
      updated_at = NOW()
  WHERE id = p_request_id;

  -- Mark competing pending requests unavailable (eligible to reopen if cancelled/expired)
  WITH updated AS (
    UPDATE exchange_requests
    SET status = 'unavailable',
        resolution_reason = 'Temporarily unavailable: seat locked for another accepted exchange.',
        updated_at = NOW()
    WHERE id <> p_request_id
      AND status = 'pending'
      AND service_id = v_req.service_id
      AND travel_date = v_req.travel_date
      AND (
        requester_journey_id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
        OR recipient_journey_id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
      )
    RETURNING id
  )
  SELECT COUNT(*) INTO v_unavail_count FROM updated;

  INSERT INTO request_status_history (request_id, from_status, to_status, actor_id, reason)
  VALUES (p_request_id, 'pending', 'accepted', p_actor_user_id, 'Seat locks acquired');

  RETURN jsonb_build_object('ok', true, 'requestId', p_request_id, 'expiresAt', v_expires, 'unavailableCount', v_unavail_count);
END;
$$;

CREATE OR REPLACE FUNCTION confirm_exchange_request(
  p_request_id UUID,
  p_actor_user_id UUID
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
  v_req exchange_requests%ROWTYPE;
  v_rec_seat seat_assignments%ROWTYPE;
  v_req_seat seat_assignments%ROWTYPE;
  v_tmp_num TEXT := '__SWAP_TMP__' || replace(gen_random_uuid()::text, '-', '');
BEGIN
  SELECT * INTO v_req FROM exchange_requests WHERE id = p_request_id FOR UPDATE;
  IF NOT FOUND OR v_req.status <> 'accepted' THEN
    RAISE EXCEPTION 'Only an accepted exchange can be confirmed' USING ERRCODE = '23505';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM journeys
    WHERE id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
      AND user_id = p_actor_user_id
  ) THEN
    RAISE EXCEPTION 'Forbidden' USING ERRCODE = '42501';
  END IF;

  SELECT * INTO v_rec_seat FROM seat_assignments WHERE journey_id = v_req.recipient_journey_id FOR UPDATE;
  SELECT * INTO v_req_seat FROM seat_assignments WHERE journey_id = v_req.requester_journey_id FOR UPDATE;

  -- 3-step swap to satisfy UNIQUE (service_id, travel_date, seat_number) within transaction
  UPDATE seat_assignments SET seat_number = v_tmp_num WHERE journey_id = v_rec_seat.journey_id;
  UPDATE seat_assignments
    SET seat_number = v_rec_seat.seat_number,
        seat_type = v_rec_seat.seat_type,
        assignment_version = assignment_version + 1,
        updated_at = NOW()
    WHERE journey_id = v_req_seat.journey_id;
  UPDATE seat_assignments
    SET seat_number = v_req_seat.seat_number,
        seat_type = v_req_seat.seat_type,
        assignment_version = assignment_version + 1,
        updated_at = NOW()
    WHERE journey_id = v_rec_seat.journey_id;

  UPDATE seat_locks SET status = 'consumed' WHERE request_id = p_request_id AND status = 'active';
  UPDATE exchange_requests SET status = 'completed', completed_at = NOW(), updated_at = NOW() WHERE id = p_request_id;
  UPDATE journeys SET willing_to_exchange = FALSE WHERE id IN (v_req.requester_journey_id, v_req.recipient_journey_id);

  INSERT INTO request_status_history (request_id, from_status, to_status, actor_id, reason)
  VALUES (p_request_id, 'accepted', 'completed', p_actor_user_id, 'Atomic swap completed');

  RETURN jsonb_build_object('ok', true, 'requestId', p_request_id, 'status', 'completed');
END;
$$;

CREATE OR REPLACE FUNCTION cancel_exchange_request(
  p_request_id UUID,
  p_actor_user_id UUID
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
  v_req exchange_requests%ROWTYPE;
  v_reopened_count INT := 0;
BEGIN
  SELECT * INTO v_req FROM exchange_requests WHERE id = p_request_id FOR UPDATE;
  IF NOT FOUND OR v_req.status <> 'accepted' THEN
    RAISE EXCEPTION 'Only an accepted, unconfirmed exchange can be cancelled' USING ERRCODE = '23505';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM journeys
    WHERE id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
      AND user_id = p_actor_user_id
  ) THEN
    RAISE EXCEPTION 'Forbidden' USING ERRCODE = '42501';
  END IF;

  UPDATE seat_locks SET status = 'released' WHERE request_id = p_request_id AND status = 'active';
  UPDATE exchange_requests
    SET status = 'cancelled',
        resolution_reason = 'Cancelled before confirmation. Seat locks released.',
        updated_at = NOW()
    WHERE id = p_request_id;

  -- Restore eligible competing unavailable requests back to pending
  WITH reopened AS (
    UPDATE exchange_requests er
    SET status = 'pending',
        resolution_reason = 'Reopened: competing seat lock was released.',
        updated_at = NOW()
    WHERE er.status = 'unavailable'
      AND er.service_id = v_req.service_id
      AND er.travel_date = v_req.travel_date
      AND (
        er.requester_journey_id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
        OR er.recipient_journey_id IN (v_req.requester_journey_id, v_req.recipient_journey_id)
      )
      AND NOT EXISTS (
        SELECT 1 FROM seat_locks sl
        WHERE sl.status = 'active'
          AND sl.journey_id IN (er.requester_journey_id, er.recipient_journey_id)
      )
    RETURNING er.id
  )
  SELECT COUNT(*) INTO v_reopened_count FROM reopened;

  INSERT INTO request_status_history (request_id, from_status, to_status, actor_id, reason)
  VALUES (p_request_id, 'accepted', 'cancelled', p_actor_user_id, 'Cancelled before confirmation; locks released.');

  RETURN jsonb_build_object('ok', true, 'requestId', p_request_id, 'reopenedCount', v_reopened_count);
END;
$$;

-- Row-Level Security (enable when connecting frontend directly via Supabase client)
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE journeys ENABLE ROW LEVEL SECURITY;
ALTER TABLE seat_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE exchange_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE seat_locks ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY;

-- Example ownership policy for passengers reading/updating their own profile
DROP POLICY IF EXISTS users_self_select ON users;
CREATE POLICY users_self_select ON users FOR SELECT USING (auth.uid()::text = auth_subject);

DROP POLICY IF EXISTS users_self_update ON users;
CREATE POLICY users_self_update ON users FOR UPDATE USING (auth.uid()::text = auth_subject);

DROP POLICY IF EXISTS journeys_owner_all ON journeys;
CREATE POLICY journeys_owner_all ON journeys FOR ALL USING (
  user_id IN (SELECT id FROM users WHERE auth_subject = auth.uid()::text)
);
