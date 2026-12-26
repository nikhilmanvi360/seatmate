#!/usr/bin/env python3
"""
Seatmate Backend PRD v1.0 — SQLite ACID + /api/v1 Server (`server.py`)
Zero external dependencies (Python 3 stdlib: sqlite3, http.server, hashlib).

Implements:
  - Full /api/v1 contract with bearer-token auth (PBKDF2 password hashing)
  - Ownership checks on every protected route (BE3)
  - SQLite WAL mode with partial unique indexes preventing duplicate locks/swaps
  - Idempotency-Key support on all mutations
  - Full request status model:
      pending, accepted, rejected, unavailable, withdrawn, cancelled, expired, completed, failed
  - Reopening eligible 'unavailable' competing requests when a lock is cancelled/expired
  - Request status history & correlation-ID audit events (never logs booking refs or secrets)
  - Real-time SSE (/api/v1/events) for multi-device sync
  - Role-protected Admin Operations API (/api/v1/admin/*)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import sqlite3
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_FILE = DATA_DIR / "seatmate.db"

PORT = int(os.environ.get("PORT", "8080"))
BOOKING_PEPPER = os.environ.get("BOOKING_REF_PEPPER", "seatmate-local-dev-pepper-change-in-prod")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@seatmate.local").lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
LOCK_TTL_MINUTES = int(os.environ.get("LOCK_TTL_MINUTES", "15"))

SEAT_TYPES = ["Window", "Aisle", "Front", "Lower Berth", "Upper Berth"]

SEED_SERVICES = [
    {
        "id": "EXP-204",
        "operator": "National Rail",
        "transport_type": "Train",
        "service_number": "EXP-204",
        "name": "EXP-204 Coastal Express",
        "ordered_stops": [
            "Central Station",
            "Oakridge",
            "Midtown Junction",
            "Harbor View",
            "Grand Terminus",
        ],
        "seat_layout": [
            {"number": "1", "type": "Lower Berth"},
            {"number": "2", "type": "Upper Berth"},
            {"number": "3", "type": "Window"},
            {"number": "4", "type": "Aisle"},
            {"number": "7", "type": "Window"},
            {"number": "8", "type": "Aisle"},
            {"number": "11", "type": "Front"},
            {"number": "12", "type": "Aisle"},
            {"number": "15", "type": "Lower Berth"},
            {"number": "16", "type": "Upper Berth"},
            {"number": "19", "type": "Aisle"},
            {"number": "20", "type": "Window"},
            {"number": "21", "type": "Lower Berth"},
            {"number": "22", "type": "Upper Berth"},
            {"number": "25", "type": "Window"},
            {"number": "26", "type": "Aisle"},
            {"number": "29", "type": "Front"},
            {"number": "30", "type": "Window"},
            {"number": "31", "type": "Lower Berth"},
            {"number": "32", "type": "Upper Berth"},
        ],
    },
    {
        "id": "SH-12002",
        "operator": "National Rail",
        "transport_type": "Train",
        "service_number": "SH-12002",
        "name": "SH-12002 Shatabdi Express",
        "ordered_stops": [
            "New Delhi",
            "Agra Cantt",
            "Gwalior",
            "Jhansi",
            "Bhopal",
        ],
        "seat_layout": [
            {"number": "1", "type": "Window"},
            {"number": "2", "type": "Aisle"},
            {"number": "3", "type": "Aisle"},
            {"number": "4", "type": "Window"},
            {"number": "5", "type": "Window"},
            {"number": "6", "type": "Aisle"},
            {"number": "7", "type": "Aisle"},
            {"number": "8", "type": "Window"},
            {"number": "9", "type": "Front"},
            {"number": "10", "type": "Front"},
            {"number": "11", "type": "Window"},
            {"number": "12", "type": "Aisle"},
            {"number": "25", "type": "Window"},
            {"number": "26", "type": "Aisle"},
        ],
    },
    {
        "id": "BUS-18",
        "operator": "Metro Express Lines",
        "transport_type": "Bus",
        "service_number": "BUS-18",
        "name": "BUS-18 Volvo AC Sleeper",
        "ordered_stops": [
            "City Hub",
            "Tech Park",
            "University Gate",
            "Airport Road",
            "Westend",
        ],
        "seat_layout": [
            {"number": "1A", "type": "Front"},
            {"number": "1B", "type": "Front"},
            {"number": "2A", "type": "Window"},
            {"number": "2B", "type": "Aisle"},
            {"number": "3A", "type": "Window"},
            {"number": "3B", "type": "Aisle"},
            {"number": "4A", "type": "Aisle"},
            {"number": "4B", "type": "Window"},
            {"number": "5A", "type": "Window"},
            {"number": "5B", "type": "Aisle"},
            {"number": "6A", "type": "Lower Berth"},
            {"number": "6B", "type": "Upper Berth"},
        ],
    },
]

db_mutex = threading.RLock()
sse_clients: list[queue.Queue[str]] = []
sse_lock = threading.Lock()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None = None) -> str:
    return (dt or now_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def hash_password(password: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000)
    return f"{s}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected = stored.split("$", 1)
    except ValueError:
        return False
    actual = hash_password(password, salt).split("$", 1)[1]
    return hmac.compare_digest(actual, expected)


def tokenize_booking_ref(ref: str) -> str | None:
    cleaned = ref.strip().upper()
    if not cleaned:
        return None
    return hmac.new(BOOKING_PEPPER.encode("utf-8"), cleaned.encode("utf-8"), hashlib.sha256).hexdigest()


def open_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    return conn


def init_db() -> None:
    with open_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
              id TEXT PRIMARY KEY,
              auth_subject TEXT UNIQUE NOT NULL,
              email TEXT UNIQUE NOT NULL,
              display_name TEXT NOT NULL,
              password_hash TEXT NOT NULL,
              role TEXT NOT NULL DEFAULT 'passenger' CHECK (role IN ('passenger', 'admin', 'operator_service')),
              status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
              token TEXT PRIMARY KEY,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at TEXT NOT NULL,
              expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS services (
              id TEXT PRIMARY KEY,
              operator TEXT NOT NULL,
              transport_type TEXT NOT NULL CHECK (transport_type IN ('Train', 'Bus')),
              service_number TEXT NOT NULL,
              name TEXT NOT NULL,
              ordered_stops TEXT NOT NULL,
              seat_layout TEXT NOT NULL,
              source TEXT NOT NULL DEFAULT 'app_managed' CHECK (source IN ('app_managed', 'operator_backed')),
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS journeys (
              id TEXT PRIMARY KEY,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              service_id TEXT NOT NULL REFERENCES services(id),
              travel_date TEXT NOT NULL,
              from_stop_id INTEGER NOT NULL CHECK (from_stop_id >= 0),
              to_stop_id INTEGER NOT NULL,
              from_stop_name TEXT NOT NULL,
              to_stop_name TEXT NOT NULL,
              preferred_seat_type TEXT NOT NULL,
              willing_to_exchange INTEGER NOT NULL DEFAULT 1,
              booking_ref_token TEXT,
              source TEXT NOT NULL DEFAULT 'app_managed',
              created_at TEXT NOT NULL,
              CHECK (from_stop_id < to_stop_id)
            );

            CREATE TABLE IF NOT EXISTS seat_assignments (
              journey_id TEXT PRIMARY KEY REFERENCES journeys(id) ON DELETE CASCADE,
              service_id TEXT NOT NULL REFERENCES services(id),
              travel_date TEXT NOT NULL,
              seat_number TEXT NOT NULL,
              seat_type TEXT NOT NULL,
              assignment_version INTEGER NOT NULL DEFAULT 1,
              updated_at TEXT NOT NULL,
              UNIQUE (service_id, travel_date, seat_number)
            );

            CREATE TABLE IF NOT EXISTS exchange_requests (
              id TEXT PRIMARY KEY,
              service_id TEXT NOT NULL REFERENCES services(id),
              travel_date TEXT NOT NULL,
              requester_journey_id TEXT NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
              recipient_journey_id TEXT NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
              requester_seat_snapshot TEXT NOT NULL,
              requester_type_snapshot TEXT NOT NULL,
              recipient_seat_snapshot TEXT NOT NULL,
              recipient_type_snapshot TEXT NOT NULL,
              status TEXT NOT NULL CHECK (
                status IN ('pending', 'accepted', 'rejected', 'unavailable', 'withdrawn', 'cancelled', 'expired', 'completed', 'failed')
              ),
              note TEXT NOT NULL DEFAULT '',
              resolution_reason TEXT NOT NULL DEFAULT '',
              requested_at TEXT NOT NULL,
              expires_at TEXT,
              completed_at TEXT,
              updated_at TEXT NOT NULL,
              CHECK (requester_journey_id <> recipient_journey_id)
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_active_accepted_requester
              ON exchange_requests (requester_journey_id) WHERE status = 'accepted';
            CREATE UNIQUE INDEX IF NOT EXISTS uq_active_accepted_recipient
              ON exchange_requests (recipient_journey_id) WHERE status = 'accepted';

            CREATE TABLE IF NOT EXISTS seat_locks (
              id TEXT PRIMARY KEY,
              request_id TEXT NOT NULL REFERENCES exchange_requests(id) ON DELETE CASCADE,
              service_id TEXT NOT NULL REFERENCES services(id),
              travel_date TEXT NOT NULL,
              locked_seat TEXT NOT NULL,
              journey_id TEXT NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
              status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired', 'consumed')),
              expiry TEXT NOT NULL,
              created_at TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_active_seat_lock
              ON seat_locks (service_id, travel_date, locked_seat) WHERE status = 'active';

            CREATE TABLE IF NOT EXISTS request_status_history (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              request_id TEXT NOT NULL REFERENCES exchange_requests(id) ON DELETE CASCADE,
              from_status TEXT,
              to_status TEXT NOT NULL,
              actor_id TEXT,
              reason TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              actor_id TEXT,
              action TEXT NOT NULL,
              entity_id TEXT NOT NULL,
              correlation_id TEXT NOT NULL,
              safe_metadata TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS idempotency_keys (
              user_id TEXT NOT NULL,
              idem_key TEXT NOT NULL,
              method TEXT NOT NULL,
              path TEXT NOT NULL,
              status_code INTEGER NOT NULL,
              response_body TEXT NOT NULL,
              created_at TEXT NOT NULL,
              PRIMARY KEY (user_id, idem_key, method, path)
            );
            """
        )

        ts = iso_utc()
        for svc in SEED_SERVICES:
            conn.execute(
                """
                INSERT OR IGNORE INTO services
                  (id, operator, transport_type, service_number, name, ordered_stops, seat_layout, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'app_managed', ?)
                """,
                (
                    svc["id"],
                    svc["operator"],
                    svc["transport_type"],
                    svc["service_number"],
                    svc["name"],
                    json.dumps(svc["ordered_stops"]),
                    json.dumps(svc["seat_layout"]),
                    ts,
                ),
            )

        admin_row = conn.execute("SELECT id FROM users WHERE email = ?", (ADMIN_EMAIL,)).fetchone()
        if not admin_row:
            aid = "USR-ADMIN"
            conn.execute(
                """
                INSERT INTO users (id, auth_subject, email, display_name, password_hash, role, status, created_at)
                VALUES (?, ?, ?, 'Operations Admin', ?, 'admin', 'active', ?)
                """,
                (aid, f"local:{aid}", ADMIN_EMAIL, hash_password(ADMIN_PASSWORD), ts),
            )


def broadcast(event_type: str, payload: dict[str, Any] | None = None) -> None:
    msg = json.dumps({"type": event_type, "timestamp": iso_utc(), **(payload or {})})
    formatted = f"data: {msg}\n\n"
    with sse_lock:
        dead: list[queue.Queue[str]] = []
        for q in sse_clients:
            try:
                q.put_nowait(formatted)
            except queue.Full:
                dead.append(q)
        for q in dead:
            sse_clients.remove(q)


def audit_log(conn: sqlite3.Connection, actor_id: str | None, action: str, entity_id: str, corr_id: str, meta: dict[str, Any] | None = None) -> None:
    conn.execute(
        """
        INSERT INTO audit_events (actor_id, action, entity_id, correlation_id, safe_metadata, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (actor_id, action, entity_id, corr_id, json.dumps(meta or {}), iso_utc()),
    )


def add_history(conn: sqlite3.Connection, request_id: str, from_status: str | None, to_status: str, actor_id: str | None, reason: str) -> None:
    conn.execute(
        """
        INSERT INTO request_status_history (request_id, from_status, to_status, actor_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (request_id, from_status, to_status, actor_id, reason, iso_utc()),
    )


def row_to_service(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "operator": row["operator"],
        "transportType": row["transport_type"],
        "serviceNumber": row["service_number"],
        "name": row["name"],
        "orderedStops": json.loads(row["ordered_stops"]),
        "seatLayout": json.loads(row["seat_layout"]),
        "source": row["source"],
    }


def serialize_journey(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    lock = conn.execute(
        """
        SELECT id, request_id, locked_seat, expiry, status
        FROM seat_locks
        WHERE journey_id = ? AND status = 'active'
        """,
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "userId": row["user_id"],
        "displayName": row["display_name"] if "display_name" in row.keys() else None,
        "serviceId": row["service_id"],
        "serviceName": row["service_name"] if "service_name" in row.keys() else row["service_id"],
        "transportType": row["transport_type"] if "transport_type" in row.keys() else None,
        "operator": row["operator"] if "operator" in row.keys() else None,
        "travelDate": row["travel_date"],
        "fromStopId": row["from_stop_id"],
        "toStopId": row["to_stop_id"],
        "fromStopName": row["from_stop_name"],
        "toStopName": row["to_stop_name"],
        "preferredSeatType": row["preferred_seat_type"],
        "willingToExchange": bool(row["willing_to_exchange"]),
        "seatNumber": row["seat_number"],
        "seatType": row["seat_type"],
        "assignmentVersion": row["assignment_version"],
        "source": row["source"],
        "isLocked": lock is not None,
        "activeLock": (
            {
                "id": lock["id"],
                "requestId": lock["request_id"],
                "lockedSeat": lock["locked_seat"],
                "expiry": lock["expiry"],
            }
            if lock
            else None
        ),
        "createdAt": row["created_at"],
    }


def journey_query_base() -> str:
    return """
        SELECT j.*, s.name AS service_name, s.transport_type, s.operator,
               u.display_name, sa.seat_number, sa.seat_type, sa.assignment_version
        FROM journeys j
        JOIN services s ON s.id = j.service_id
        JOIN users u ON u.id = j.user_id
        JOIN seat_assignments sa ON sa.journey_id = j.id
    """


def segments_overlap(a_from: int, a_to: int, b_from: int, b_to: int) -> tuple[bool, int, int]:
    start = max(a_from, b_from)
    end = min(a_to, b_to)
    return start < end, start, end


def evaluate_preference(req_seat: str, req_pref: str, tgt_seat: str, tgt_pref: str) -> dict[str, Any]:
    req_ok = tgt_seat == req_pref
    tgt_ok = req_seat == tgt_pref
    if req_ok and tgt_ok:
        return {"level": "mutual", "score": 100, "label": "Mutual Match"}
    if req_ok:
        return {"level": "one-way", "score": 75, "label": "Matches Your Preference"}
    if tgt_ok:
        return {"level": "reverse", "score": 50, "label": "Matches Their Preference"}
    return {"level": "none", "score": 0, "label": "Different Type"}


def restore_eligible_competing_requests(
    conn: sqlite3.Connection,
    service_id: str,
    travel_date: str,
    journey_ids: list[str],
    actor_id: str | None,
    corr_id: str,
) -> list[str]:
    """
    When an accepted lock is cancelled or expired, restore competing 'unavailable'
    requests back to 'pending' if neither journey is currently locked and seat
    snapshots still match.
    """
    placeholders = ",".join("?" for _ in journey_ids)
    rows = conn.execute(
        f"""
        SELECT * FROM exchange_requests
        WHERE status = 'unavailable'
          AND service_id = ?
          AND travel_date = ?
          AND (requester_journey_id IN ({placeholders}) OR recipient_journey_id IN ({placeholders}))
        """,
        [service_id, travel_date, *journey_ids, *journey_ids],
    ).fetchall()

    restored: list[str] = []
    ts = iso_utc()
    for r in rows:
        req_sa = conn.execute("SELECT seat_number FROM seat_assignments WHERE journey_id = ?", (r["requester_journey_id"],)).fetchone()
        rec_sa = conn.execute("SELECT seat_number FROM seat_assignments WHERE journey_id = ?", (r["recipient_journey_id"],)).fetchone()
        if not req_sa or not rec_sa:
            continue
        if req_sa["seat_number"] != r["requester_seat_snapshot"] or rec_sa["seat_number"] != r["recipient_seat_snapshot"]:
            continue
        active_lock = conn.execute(
            """
            SELECT 1 FROM seat_locks
            WHERE status = 'active' AND journey_id IN (?, ?)
            """,
            (r["requester_journey_id"], r["recipient_journey_id"]),
        ).fetchone()
        if active_lock:
            continue

        conn.execute(
            """
            UPDATE exchange_requests
            SET status = 'pending',
                resolution_reason = 'Reopened: competing seat lock was released.',
                updated_at = ?
            WHERE id = ?
            """,
            (ts, r["id"]),
        )
        add_history(conn, r["id"], "unavailable", "pending", actor_id, "Seat lock released; request reopened.")
        audit_log(conn, actor_id, "REQUEST_REOPENED", r["id"], corr_id, {"serviceId": service_id})
        restored.append(r["id"])

    return restored


def expire_overdue_locks() -> None:
    """Marks overdue accepted exchanges expired, releases their locks, and reopens competing requests."""
    ts = iso_utc()
    changed = False
    with db_mutex, open_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            overdue = conn.execute(
                """
                SELECT * FROM exchange_requests
                WHERE status = 'accepted' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (ts,),
            ).fetchall()
            for r in overdue:
                conn.execute(
                    "UPDATE seat_locks SET status = 'expired' WHERE request_id = ? AND status = 'active'",
                    (r["id"],),
                )
                conn.execute(
                    """
                    UPDATE exchange_requests
                    SET status = 'expired',
                        resolution_reason = 'Hold expired before final confirmation. Seat locks released.',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, r["id"]),
                )
                corr = make_id("EXP")
                add_history(conn, r["id"], "accepted", "expired", None, "Lock hold expired.")
                audit_log(conn, None, "LOCK_EXPIRED", r["id"], corr, {"serviceId": r["service_id"]})
                restore_eligible_competing_requests(
                    conn,
                    r["service_id"],
                    r["travel_date"],
                    [r["requester_journey_id"], r["recipient_journey_id"]],
                    None,
                    corr,
                )
                changed = True
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
    if changed:
        broadcast("state_changed", {"reason": "lock_expired"})


def serialize_request(conn: sqlite3.Connection, row: sqlite3.Row, include_history: bool = False) -> dict[str, Any]:
    req_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (row["requester_journey_id"],)).fetchone()
    rec_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (row["recipient_journey_id"],)).fetchone()
    overlap = None
    if req_j and rec_j:
        svc = conn.execute("SELECT ordered_stops FROM services WHERE id = ?", (row["service_id"],)).fetchone()
        stops = json.loads(svc["ordered_stops"]) if svc else []
        ok, s_i, e_i = segments_overlap(req_j["from_stop_id"], req_j["to_stop_id"], rec_j["from_stop_id"], rec_j["to_stop_id"])
        if ok and stops:
            overlap = {"compatible": True, "overlapFrom": stops[s_i], "overlapTo": stops[e_i], "overlapLegs": e_i - s_i}
        else:
            overlap = {"compatible": ok}

    payload: dict[str, Any] = {
        "id": row["id"],
        "serviceId": row["service_id"],
        "travelDate": row["travel_date"],
        "requesterJourneyId": row["requester_journey_id"],
        "recipientJourneyId": row["recipient_journey_id"],
        "requesterName": req_j["display_name"] if req_j else None,
        "recipientName": rec_j["display_name"] if rec_j else None,
        "requesterUserId": req_j["user_id"] if req_j else None,
        "recipientUserId": rec_j["user_id"] if rec_j else None,
        "requesterSeatSnapshot": row["requester_seat_snapshot"],
        "requesterTypeSnapshot": row["requester_type_snapshot"],
        "recipientSeatSnapshot": row["recipient_seat_snapshot"],
        "recipientTypeSnapshot": row["recipient_type_snapshot"],
        "status": row["status"],
        "note": row["note"],
        "resolutionReason": row["resolution_reason"],
        "requestedAt": row["requested_at"],
        "expiresAt": row["expires_at"],
        "completedAt": row["completed_at"],
        "updatedAt": row["updated_at"],
        "overlap": overlap,
    }
    if include_history:
        hist = conn.execute(
            "SELECT from_status, to_status, actor_id, reason, created_at FROM request_status_history WHERE request_id = ? ORDER BY id ASC",
            (row["id"],),
        ).fetchall()
        payload["history"] = [
            {
                "fromStatus": h["from_status"],
                "toStatus": h["to_status"],
                "actorId": h["actor_id"],
                "reason": h["reason"],
                "createdAt": h["created_at"],
            }
            for h in hist
        ]
    return payload


def verify_integrity(conn: sqlite3.Connection) -> dict[str, Any]:
    dup_seats = conn.execute(
        """
        SELECT service_id, travel_date, seat_number, COUNT(*) AS cnt
        FROM seat_assignments
        GROUP BY service_id, travel_date, seat_number
        HAVING cnt > 1
        """
    ).fetchall()
    dup_locks = conn.execute(
        """
        SELECT service_id, travel_date, locked_seat, COUNT(*) AS cnt
        FROM seat_locks
        WHERE status = 'active'
        GROUP BY service_id, travel_date, locked_seat
        HAVING cnt > 1
        """
    ).fetchall()
    total_seats = conn.execute("SELECT COUNT(*) AS c FROM seat_assignments").fetchone()["c"]
    active_locks = conn.execute("SELECT COUNT(*) AS c FROM seat_locks WHERE status = 'active'").fetchone()["c"]
    return {
        "ok": len(dup_seats) == 0 and len(dup_locks) == 0,
        "totalSeatsAssigned": total_seats,
        "activeLockCount": active_locks,
        "duplicateSeats": len(dup_seats),
        "duplicateLocks": len(dup_locks),
    }


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class SeatmateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Never log tokens, passwords, or booking references
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}")

    def correlation_id(self) -> str:
        return self.headers.get("X-Correlation-Id") or make_id("CORR")

    def send_json(self, status: int, data: dict[str, Any], corr_id: str | None = None) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if corr_id:
            self.send_header("X-Correlation-Id", corr_id)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def current_user(self, conn: sqlite3.Connection) -> sqlite3.Row | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if not token:
            return None
        row = conn.execute(
            """
            SELECT u.* FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ? AND s.expires_at > ? AND u.status = 'active'
            """,
            (token, iso_utc()),
        ).fetchone()
        return row

    def check_idempotency(self, conn: sqlite3.Connection, user_id: str, method: str, path: str) -> tuple[int, dict[str, Any]] | None:
        key = self.headers.get("Idempotency-Key", "").strip()
        if not key:
            return None
        row = conn.execute(
            "SELECT status_code, response_body FROM idempotency_keys WHERE user_id = ? AND idem_key = ? AND method = ? AND path = ?",
            (user_id, key, method, path),
        ).fetchone()
        if row:
            return int(row["status_code"]), json.loads(row["response_body"])
        return None

    def store_idempotency(self, conn: sqlite3.Connection, user_id: str, method: str, path: str, status: int, body: dict[str, Any]) -> None:
        key = self.headers.get("Idempotency-Key", "").strip()
        if not key:
            return
        conn.execute(
            """
            INSERT OR REPLACE INTO idempotency_keys (user_id, idem_key, method, path, status_code, response_body, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, key, method, path, status, json.dumps(body), iso_utc()),
        )

    def serve_static(self, rel_path: str) -> None:
        safe = (BASE_DIR / rel_path.lstrip("/")).resolve()
        if not str(safe).startswith(str(BASE_DIR)) or not safe.is_file():
            return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        ctype, _ = mimetypes.guess_type(str(safe))
        ctype = ctype or "application/octet-stream"
        data = safe.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith("text/") or ctype == "application/javascript" else ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def handle_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        client_q: queue.Queue[str] = queue.Queue(maxsize=32)
        with sse_lock:
            sse_clients.append(client_q)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = client_q.get(timeout=20)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with sse_lock:
                if client_q in sse_clients:
                    sse_clients.remove(client_q)

    # ------------------------- GET -------------------------
    def do_GET(self) -> None:
        expire_overdue_locks()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        corr = self.correlation_id()

        if path == "/api/v1/events":
            return self.handle_sse()

        if path == "/api/v1/services":
            with open_db() as conn:
                rows = conn.execute("SELECT * FROM services ORDER BY id ASC").fetchall()
            return self.send_json(
                HTTPStatus.OK,
                {"ok": True, "services": [row_to_service(r) for r in rows], "seatTypes": SEAT_TYPES},
                corr,
            )

        if path == "/api/v1/me":
            with open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                return self.send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "user": {
                            "id": user["id"],
                            "email": user["email"],
                            "displayName": user["display_name"],
                            "role": user["role"],
                            "status": user["status"],
                            "createdAt": user["created_at"],
                        },
                    },
                    corr,
                )

        if path == "/api/v1/me/journeys":
            with open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                rows = conn.execute(
                    journey_query_base() + " WHERE j.user_id = ? ORDER BY j.created_at DESC",
                    (user["id"],),
                ).fetchall()
                return self.send_json(
                    HTTPStatus.OK,
                    {"ok": True, "journeys": [serialize_journey(conn, r) for r in rows]},
                    corr,
                )

        m = re.fullmatch(r"/api/v1/journeys/([^/]+)/matches", path)
        if m:
            jid = urllib.parse.unquote(m.group(1))
            return self._get_matches(jid, corr)

        m = re.fullmatch(r"/api/v1/services/([^/]+)/seat-map", path)
        if m:
            sid = urllib.parse.unquote(m.group(1))
            tdate = (qs.get("travelDate") or [""])[0].strip()
            with open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                svc = conn.execute("SELECT * FROM services WHERE id = ?", (sid,)).fetchone()
                if not svc:
                    return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Service not found."}, corr)
                params: list[Any] = [sid]
                q = journey_query_base() + " WHERE j.service_id = ?"
                if tdate:
                    q += " AND j.travel_date = ?"
                    params.append(tdate)
                rows = conn.execute(q, params).fetchall()
                seats = [
                    {
                        "journeyId": r["id"],
                        "isMine": r["user_id"] == user["id"],
                        "seatNumber": r["seat_number"],
                        "seatType": r["seat_type"],
                        "preferredSeatType": r["preferred_seat_type"],
                        "willingToExchange": bool(r["willing_to_exchange"]),
                        "isLocked": bool(
                            conn.execute("SELECT 1 FROM seat_locks WHERE journey_id = ? AND status = 'active'", (r["id"],)).fetchone()
                        ),
                        "displayName": r["display_name"] if (r["user_id"] == user["id"] or user["role"] == "admin") else "Occupied",
                    }
                    for r in rows
                ]
                return self.send_json(HTTPStatus.OK, {"ok": True, "service": row_to_service(svc), "seats": seats}, corr)

        if path == "/api/v1/exchange-requests":
            direction = (qs.get("direction") or ["all"])[0].strip().lower()
            limit = min(max(int((qs.get("limit") or ["50"])[0]), 1), 100)
            offset = max(int((qs.get("offset") or ["0"])[0]), 0)
            with open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                if direction == "incoming":
                    where = "rec.user_id = ?"
                    params = [user["id"], limit, offset]
                elif direction == "outgoing":
                    where = "req.user_id = ?"
                    params = [user["id"], limit, offset]
                else:
                    where = "(req.user_id = ? OR rec.user_id = ?)"
                    params = [user["id"], user["id"], limit, offset]

                rows = conn.execute(
                    f"""
                    SELECT er.* FROM exchange_requests er
                    JOIN journeys req ON req.id = er.requester_journey_id
                    JOIN journeys rec ON rec.id = er.recipient_journey_id
                    WHERE {where}
                    ORDER BY er.updated_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    params,
                ).fetchall()
                return self.send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "requests": [serialize_request(conn, r) for r in rows],
                        "pagination": {"limit": limit, "offset": offset, "count": len(rows)},
                    },
                    corr,
                )

        m = re.fullmatch(r"/api/v1/exchange-requests/([^/]+)", path)
        if m:
            rid = urllib.parse.unquote(m.group(1))
            with open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
                if not row:
                    return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Exchange request not found."}, corr)
                req_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (row["requester_journey_id"],)).fetchone()
                rec_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (row["recipient_journey_id"],)).fetchone()
                if user["role"] != "admin" and user["id"] not in (req_j["user_id"], rec_j["user_id"]):
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)
                return self.send_json(HTTPStatus.OK, {"ok": True, "request": serialize_request(conn, row, include_history=True)}, corr)

        # Admin GET endpoints
        if path == "/api/v1/admin/overview":
            return self._get_admin_overview(corr)
        if path == "/api/v1/admin/export.csv":
            return self._get_admin_export_csv(corr)

        # Static pages
        if path in ("/", "/index.html"):
            return self.serve_static("index.html")
        if path in ("/admin", "/admin/", "/admin.html"):
            return self.serve_static("admin.html")
        if path.startswith("/api/"):
            return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "API endpoint not found."}, corr)
        return self.serve_static(path)

    # ------------------------- PATCH -------------------------
    def do_PATCH(self) -> None:
        expire_overdue_locks()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = self.correlation_id()
        try:
            body = self.read_json()
        except Exception:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body."}, corr)

        if path == "/api/v1/me":
            with db_mutex, open_db() as conn:
                user = self.current_user(conn)
                if not user:
                    return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
                display_name = str(body.get("displayName", "")).strip()
                if not display_name:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "displayName cannot be empty."}, corr)
                conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name, user["id"]))
                audit_log(conn, user["id"], "PROFILE_UPDATED", user["id"], corr, {"displayName": display_name})
                return self.send_json(
                    HTTPStatus.OK,
                    {"ok": True, "user": {"id": user["id"], "email": user["email"], "displayName": display_name, "role": user["role"]}},
                    corr,
                )

        m = re.fullmatch(r"/api/v1/journeys/([^/]+)/preference", path)
        if m:
            jid = urllib.parse.unquote(m.group(1))
            return self._patch_journey_preference(jid, body, corr)

        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found."}, corr)

    # ------------------------- POST -------------------------
    def do_POST(self) -> None:
        expire_overdue_locks()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = self.correlation_id()
        try:
            body = self.read_json()
        except Exception:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body."}, corr)

        if path == "/api/v1/auth/register":
            return self._auth_register(body, corr)
        if path in ("/api/v1/auth/login", "/api/v1/admin/login"):
            return self._auth_login(body, corr, require_admin=(path == "/api/v1/admin/login"))
        if path == "/api/v1/auth/logout":
            return self._auth_logout(corr)
        if path == "/api/v1/journeys":
            return self._create_journey(body, corr)
        if path == "/api/v1/exchange-requests":
            return self._create_request(body, path, corr)

        m = re.fullmatch(r"/api/v1/exchange-requests/([^/]+)/(accept|reject|withdraw|cancel|confirm)", path)
        if m:
            rid = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            if action == "accept":
                return self._accept_request(rid, path, corr)
            if action == "reject":
                return self._reject_request(rid, body, path, corr)
            if action == "withdraw":
                return self._withdraw_request(rid, path, corr)
            if action == "cancel":
                return self._cancel_request(rid, path, corr)
            if action == "confirm":
                return self._confirm_request(rid, path, corr)

        m = re.fullmatch(r"/api/v1/admin/locks/([^/]+)/release", path)
        if m:
            return self._admin_release_lock(urllib.parse.unquote(m.group(1)), corr)
        if path == "/api/v1/admin/clear-all":
            return self._admin_clear_all(corr)

        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found."}, corr)

    # ------------------------- DELETE -------------------------
    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = self.correlation_id()
        m = re.fullmatch(r"/api/v1/admin/journeys/([^/]+)", path)
        if m:
            return self._admin_delete_journey(urllib.parse.unquote(m.group(1)), corr)
        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found."}, corr)

    # ------------------------- Handlers -------------------------
    def _auth_register(self, body: dict[str, Any], corr: str) -> None:
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        display_name = str(body.get("displayName", "")).strip()
        if not email or "@" not in email:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Valid email address is required."}, corr)
        if len(password) < 6:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Password must be at least 6 characters."}, corr)
        if not display_name:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Display name is required."}, corr)

        with db_mutex, open_db() as conn:
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "An account with this email already exists."}, corr)
            uid = make_id("USR")
            ts = iso_utc()
            token = secrets.token_urlsafe(32)
            exp = iso_utc(now_utc() + timedelta(days=7))
            conn.execute(
                """
                INSERT INTO users (id, auth_subject, email, display_name, password_hash, role, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'passenger', 'active', ?)
                """,
                (uid, f"local:{uid}", email, display_name, hash_password(password), ts),
            )
            conn.execute("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (token, uid, ts, exp))
            audit_log(conn, uid, "USER_REGISTERED", uid, corr, {"role": "passenger"})
        return self.send_json(
            HTTPStatus.CREATED,
            {
                "ok": True,
                "token": token,
                "user": {"id": uid, "email": email, "displayName": display_name, "role": "passenger"},
            },
            corr,
        )

    def _auth_login(self, body: dict[str, Any], corr: str, require_admin: bool = False) -> None:
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        with db_mutex, open_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE email = ? AND status = 'active'", (email,)).fetchone()
            if not user or not verify_password(password, user["password_hash"]):
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid email or password."}, corr)
            if require_admin and user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator role required."}, corr)
            token = secrets.token_urlsafe(32)
            ts = iso_utc()
            exp = iso_utc(now_utc() + timedelta(days=7))
            conn.execute("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (token, user["id"], ts, exp))
            audit_log(conn, user["id"], "USER_LOGIN", user["id"], corr, {"role": user["role"]})
        return self.send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "token": token,
                "user": {"id": user["id"], "email": user["email"], "displayName": user["display_name"], "role": user["role"]},
            },
            corr,
        )

    def _auth_logout(self, corr: str) -> None:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            tok = auth[7:].strip()
            with db_mutex, open_db() as conn:
                conn.execute("DELETE FROM sessions WHERE token = ?", (tok,))
        return self.send_json(HTTPStatus.OK, {"ok": True}, corr)

    def _create_journey(self, body: dict[str, Any], corr: str) -> None:
        service_id = str(body.get("serviceId", "")).strip().upper()
        travel_date = str(body.get("travelDate", "")).strip()
        from_stop = str(body.get("fromStop", "")).strip()
        to_stop = str(body.get("toStop", "")).strip()
        seat_number = str(body.get("seatNumber", "")).strip().upper()
        seat_type = str(body.get("seatType", "")).strip()
        pref_type = str(body.get("preferredSeatType", "")).strip()
        willing = 1 if body.get("willingToExchange", True) else 0
        booking_ref_token = tokenize_booking_ref(str(body.get("bookingRef", "")))

        if not all([service_id, travel_date, from_stop, to_stop, seat_number]):
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "All journey and seat fields are required."}, corr)
        if seat_type not in SEAT_TYPES or pref_type not in SEAT_TYPES:
            return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid seat type."}, corr)

        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            svc = conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
            if not svc:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Service not found."}, corr)
            stops = json.loads(svc["ordered_stops"])
            try:
                from_idx = next(i for i, s in enumerate(stops) if s.lower() == from_stop.lower())
                to_idx = next(i for i, s in enumerate(stops) if s.lower() == to_stop.lower())
            except StopIteration:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid stop for selected service."}, corr)
            if from_idx >= to_idx:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Boarding stop must precede destination stop."}, corr)

            jid = make_id("JRN")
            ts = iso_utc()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO journeys
                      (id, user_id, service_id, travel_date, from_stop_id, to_stop_id, from_stop_name, to_stop_name,
                       preferred_seat_type, willing_to_exchange, booking_ref_token, source, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'app_managed', ?)
                    """,
                    (jid, user["id"], service_id, travel_date, from_idx, to_idx, stops[from_idx], stops[to_idx], pref_type, willing, booking_ref_token, ts),
                )
                conn.execute(
                    """
                    INSERT INTO seat_assignments
                      (journey_id, service_id, travel_date, seat_number, seat_type, assignment_version, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    """,
                    (jid, service_id, travel_date, seat_number, seat_type, ts),
                )
                audit_log(conn, user["id"], "JOURNEY_CREATED", jid, corr, {"serviceId": service_id, "travelDate": travel_date, "seat": seat_number})
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Seat {seat_number} is already assigned on {service_id} ({travel_date})."}, corr)

            row = conn.execute(journey_query_base() + " WHERE j.id = ?", (jid,)).fetchone()
            payload = {"ok": True, "journey": serialize_journey(conn, row)}

        broadcast("state_changed", {"reason": "journey_created"})
        return self.send_json(HTTPStatus.CREATED, payload, corr)

    def _patch_journey_preference(self, jid: str, body: dict[str, Any], corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            j = conn.execute("SELECT * FROM journeys WHERE id = ?", (jid,)).fetchone()
            if not j:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            if j["user_id"] != user["id"] and user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "You do not own this journey."}, corr)

            pref = str(body.get("preferredSeatType", j["preferred_seat_type"]))
            if pref not in SEAT_TYPES:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid seat type."}, corr)
            willing = int(bool(body.get("willingToExchange", j["willing_to_exchange"])))
            if willing == 0:
                locked = conn.execute("SELECT 1 FROM seat_locks WHERE journey_id = ? AND status = 'active'", (jid,)).fetchone()
                if locked:
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Cannot opt out while seat is locked in an accepted exchange."}, corr)

            conn.execute("UPDATE journeys SET preferred_seat_type = ?, willing_to_exchange = ? WHERE id = ?", (pref, willing, jid))
            audit_log(conn, user["id"], "PREFERENCE_UPDATED", jid, corr, {"preferredSeatType": pref, "willing": bool(willing)})
            row = conn.execute(journey_query_base() + " WHERE j.id = ?", (jid,)).fetchone()
            payload = {"ok": True, "journey": serialize_journey(conn, row)}

        broadcast("state_changed", {"reason": "preference_updated"})
        return self.send_json(HTTPStatus.OK, payload, corr)

    def _get_matches(self, jid: str, corr: str) -> None:
        with open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            me = conn.execute(journey_query_base() + " WHERE j.id = ?", (jid,)).fetchone()
            if not me:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            if me["user_id"] != user["id"] and user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "You do not own this journey."}, corr)

            svc = conn.execute("SELECT ordered_stops FROM services WHERE id = ?", (me["service_id"],)).fetchone()
            stops = json.loads(svc["ordered_stops"]) if svc else []
            candidates = conn.execute(
                journey_query_base()
                + """
                WHERE j.service_id = ? AND j.travel_date = ? AND j.id <> ? AND j.willing_to_exchange = 1
                """,
                (me["service_id"], me["travel_date"], jid),
            ).fetchall()

            matches = []
            for other in candidates:
                ok, s_i, e_i = segments_overlap(me["from_stop_id"], me["to_stop_id"], other["from_stop_id"], other["to_stop_id"])
                if not ok:
                    continue
                pref = evaluate_preference(me["seat_type"], me["preferred_seat_type"], other["seat_type"], other["preferred_seat_type"])
                if pref["level"] == "none":
                    continue
                other_ser = serialize_journey(conn, other)
                existing = conn.execute(
                    """
                    SELECT id, status FROM exchange_requests
                    WHERE status IN ('pending', 'accepted', 'unavailable')
                      AND ((requester_journey_id = ? AND recipient_journey_id = ?)
                        OR (requester_journey_id = ? AND recipient_journey_id = ?))
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (jid, other["id"], other["id"], jid),
                ).fetchone()
                matches.append(
                    {
                        "journey": {
                            "id": other_ser["id"],
                            "displayName": other_ser["displayName"],
                            "fromStopName": other_ser["fromStopName"],
                            "toStopName": other_ser["toStopName"],
                            "seatNumber": other_ser["seatNumber"],
                            "seatType": other_ser["seatType"],
                            "preferredSeatType": other_ser["preferredSeatType"],
                            "isLocked": other_ser["isLocked"],
                            "source": other_ser["source"],
                        },
                        "overlap": {
                            "overlapFrom": stops[s_i] if stops else me["from_stop_name"],
                            "overlapTo": stops[e_i] if stops else me["to_stop_name"],
                            "overlapLegs": e_i - s_i,
                        },
                        "preference": pref,
                        "existingRequest": {"id": existing["id"], "status": existing["status"]} if existing else None,
                    }
                )

            matches.sort(key=lambda x: (1 if x["journey"]["isLocked"] else 0, -x["preference"]["score"], -x["overlap"]["overlapLegs"]))
            return self.send_json(HTTPStatus.OK, {"ok": True, "matches": matches}, corr)

    def _create_request(self, body: dict[str, Any], path: str, corr: str) -> None:
        req_jid = str(body.get("requesterJourneyId", "")).strip()
        rec_jid = str(body.get("recipientJourneyId", "")).strip()
        note = str(body.get("note", "")).strip()

        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)

            req_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (req_jid,)).fetchone()
            rec_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (rec_jid,)).fetchone()
            if not req_j or not rec_j:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            if req_j["user_id"] != user["id"]:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "You can only create requests from your own journey."}, corr)
            if req_j["id"] == rec_j["id"]:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cannot request your own seat."}, corr)
            if req_j["service_id"] != rec_j["service_id"] or req_j["travel_date"] != rec_j["travel_date"]:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both journeys must use the same service and date."}, corr)

            ok, _, _ = segments_overlap(req_j["from_stop_id"], req_j["to_stop_id"], rec_j["from_stop_id"], rec_j["to_stop_id"])
            if not ok:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Journey segments do not overlap."}, corr)
            if not rec_j["willing_to_exchange"] or not req_j["willing_to_exchange"]:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Both passengers must be opted in to exchange."}, corr)

            if conn.execute("SELECT 1 FROM seat_locks WHERE status = 'active' AND journey_id IN (?, ?)", (req_jid, rec_jid)).fetchone():
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "One of the seats is currently locked for another exchange."}, corr)

            dup = conn.execute(
                """
                SELECT id FROM exchange_requests
                WHERE status IN ('pending', 'accepted')
                  AND requester_journey_id = ? AND recipient_journey_id = ?
                """,
                (req_jid, rec_jid),
            ).fetchone()
            if dup:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "An active request already exists for this seat."}, corr)

            rid = make_id("REQ")
            ts = iso_utc()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO exchange_requests
                  (id, service_id, travel_date, requester_journey_id, recipient_journey_id,
                   requester_seat_snapshot, requester_type_snapshot, recipient_seat_snapshot, recipient_type_snapshot,
                   status, note, resolution_reason, requested_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '', ?, ?)
                """,
                (
                    rid,
                    req_j["service_id"],
                    req_j["travel_date"],
                    req_jid,
                    rec_jid,
                    req_j["seat_number"],
                    req_j["seat_type"],
                    rec_j["seat_number"],
                    rec_j["seat_type"],
                    note,
                    ts,
                    ts,
                ),
            )
            add_history(conn, rid, None, "pending", user["id"], "Request created.")
            audit_log(conn, user["id"], "REQUEST_CREATED", rid, corr, {"serviceId": req_j["service_id"], "targetSeat": rec_j["seat_number"]})
            row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            payload = {"ok": True, "request": serialize_request(conn, row, include_history=True)}
            self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.CREATED, payload)
            conn.execute("COMMIT")

        broadcast("state_changed", {"reason": "request_created", "requestId": rid})
        return self.send_json(HTTPStatus.CREATED, payload, corr)

    def _accept_request(self, rid: str, path: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)

            conn.execute("BEGIN IMMEDIATE")
            try:
                req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
                if not req:
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
                rec_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (req["recipient_journey_id"],)).fetchone()
                req_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (req["requester_journey_id"],)).fetchone()
                if rec_j["user_id"] != user["id"]:
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Only the recipient can accept this request."}, corr)
                if req["status"] != "pending":
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Request cannot be accepted (status: {req['status']})."}, corr)
                if rec_j["seat_number"] != req["recipient_seat_snapshot"] or req_j["seat_number"] != req["requester_seat_snapshot"]:
                    conn.execute("UPDATE exchange_requests SET status = 'failed', resolution_reason = 'Seat changed before acceptance.', updated_at = ? WHERE id = ?", (iso_utc(), rid))
                    add_history(conn, rid, "pending", "failed", user["id"], "Seat assignment changed.")
                    conn.execute("COMMIT")
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Seat assignment changed since this request was created."}, corr)

                ts = iso_utc()
                exp = iso_utc(now_utc() + timedelta(minutes=LOCK_TTL_MINUTES))
                # DB partial unique index uq_active_seat_lock enforces at most ONE active lock per seat
                conn.execute(
                    """
                    INSERT INTO seat_locks (id, request_id, service_id, travel_date, locked_seat, journey_id, status, expiry, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (make_id("LCK"), rid, req["service_id"], req["travel_date"], rec_j["seat_number"], rec_j["id"], exp, ts),
                )
                conn.execute(
                    """
                    INSERT INTO seat_locks (id, request_id, service_id, travel_date, locked_seat, journey_id, status, expiry, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (make_id("LCK"), rid, req["service_id"], req["travel_date"], req_j["seat_number"], req_j["id"], exp, ts),
                )
                conn.execute(
                    """
                    UPDATE exchange_requests
                    SET status = 'accepted',
                        expires_at = ?,
                        resolution_reason = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (exp, f"Accepted. Seats {rec_j['seat_number']} & {req_j['seat_number']} locked pending confirmation.", ts, rid),
                )
                add_history(conn, rid, "pending", "accepted", user["id"], "Atomic seat locks acquired.")
                audit_log(conn, user["id"], "LOCK_ACQUIRED", rid, corr, {"seats": [rec_j["seat_number"], req_j["seat_number"]], "expiresAt": exp})

                # Mark competing pending requests 'unavailable' (reopenable on cancel/expiry)
                competing = conn.execute(
                    """
                    SELECT id FROM exchange_requests
                    WHERE id <> ? AND status = 'pending'
                      AND service_id = ? AND travel_date = ?
                      AND (requester_journey_id IN (?, ?) OR recipient_journey_id IN (?, ?))
                    """,
                    (rid, req["service_id"], req["travel_date"], req_j["id"], rec_j["id"], req_j["id"], rec_j["id"]),
                ).fetchall()
                unavail_ids = [c["id"] for c in competing]
                for cid in unavail_ids:
                    conn.execute(
                        """
                        UPDATE exchange_requests
                        SET status = 'unavailable',
                            resolution_reason = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (f"Temporarily unavailable: seat locked for exchange {rid}.", ts, cid),
                    )
                    add_history(conn, cid, "pending", "unavailable", user["id"], f"Seat locked by {rid}.")
                    audit_log(conn, user["id"], "REQUEST_UNAVAILABLE", cid, corr, {"blockedBy": rid})

                updated = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
                payload = {"ok": True, "request": serialize_request(conn, updated, include_history=True), "unavailableIds": unavail_ids}
                self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.OK, payload)
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Seat lock conflict: seat is already locked or passenger has another accepted exchange."}, corr)

        broadcast("state_changed", {"reason": "request_accepted", "requestId": rid})
        return self.send_json(HTTPStatus.OK, payload, corr)

    def _reject_request(self, rid: str, body: dict[str, Any], path: str, corr: str) -> None:
        reason = str(body.get("reason", "")).strip() or "Declined by recipient."
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            if not req:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
            rec_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (req["recipient_journey_id"],)).fetchone()
            if rec_j["user_id"] != user["id"]:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Only the recipient can reject this request."}, corr)
            if req["status"] != "pending":
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Only pending requests can be rejected (status: {req['status']})."}, corr)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE exchange_requests SET status = 'rejected', resolution_reason = ?, updated_at = ? WHERE id = ?", (reason, iso_utc(), rid))
            add_history(conn, rid, "pending", "rejected", user["id"], reason)
            audit_log(conn, user["id"], "REQUEST_REJECTED", rid, corr)
            row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            payload = {"ok": True, "request": serialize_request(conn, row, include_history=True)}
            self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.OK, payload)
            conn.execute("COMMIT")
        broadcast("state_changed", {"reason": "request_rejected", "requestId": rid})
        return self.send_json(HTTPStatus.OK, payload, corr)

    def _withdraw_request(self, rid: str, path: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            if not req:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
            req_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (req["requester_journey_id"],)).fetchone()
            if req_j["user_id"] != user["id"]:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Only the requester can withdraw this request."}, corr)
            if req["status"] not in ("pending", "unavailable"):
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Cannot withdraw request with status '{req['status']}'."}, corr)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE exchange_requests SET status = 'withdrawn', resolution_reason = 'Withdrawn by requester.', updated_at = ? WHERE id = ?", (iso_utc(), rid))
            add_history(conn, rid, req["status"], "withdrawn", user["id"], "Withdrawn by requester.")
            audit_log(conn, user["id"], "REQUEST_WITHDRAWN", rid, corr)
            row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            payload = {"ok": True, "request": serialize_request(conn, row, include_history=True)}
            self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.OK, payload)
            conn.execute("COMMIT")
        broadcast("state_changed", {"reason": "request_withdrawn", "requestId": rid})
        return self.send_json(HTTPStatus.OK, payload, corr)

    def _cancel_request(self, rid: str, path: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            if not req:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
            req_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (req["requester_journey_id"],)).fetchone()
            rec_j = conn.execute("SELECT user_id FROM journeys WHERE id = ?", (req["recipient_journey_id"],)).fetchone()
            if user["id"] not in (req_j["user_id"], rec_j["user_id"]):
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)
            if req["status"] != "accepted":
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Only an accepted, unconfirmed exchange can be cancelled here."}, corr)

            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE seat_locks SET status = 'released' WHERE request_id = ? AND status = 'active'", (rid,))
            conn.execute(
                """
                UPDATE exchange_requests
                SET status = 'cancelled',
                    resolution_reason = 'Cancelled before confirmation. Seat locks released.',
                    updated_at = ?
                WHERE id = ?
                """,
                (iso_utc(), rid),
            )
            add_history(conn, rid, "accepted", "cancelled", user["id"], "Cancelled before final confirmation; locks released.")
            audit_log(conn, user["id"], "LOCK_RELEASED", rid, corr)
            reopened = restore_eligible_competing_requests(
                conn,
                req["service_id"],
                req["travel_date"],
                [req["requester_journey_id"], req["recipient_journey_id"]],
                user["id"],
                corr,
            )
            row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            payload = {"ok": True, "request": serialize_request(conn, row, include_history=True), "reopenedIds": reopened}
            self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.OK, payload)
            conn.execute("COMMIT")
        broadcast("state_changed", {"reason": "request_cancelled", "requestId": rid})
        return self.send_json(HTTPStatus.OK, payload, corr)

    def _confirm_request(self, rid: str, path: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            cached = self.check_idempotency(conn, user["id"], "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)

            conn.execute("BEGIN IMMEDIATE")
            try:
                req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
                if not req:
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
                if req["status"] != "accepted":
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Only an accepted (locked) exchange can be confirmed."}, corr)
                req_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (req["requester_journey_id"],)).fetchone()
                rec_j = conn.execute(journey_query_base() + " WHERE j.id = ?", (req["recipient_journey_id"],)).fetchone()
                if user["id"] not in (req_j["user_id"], rec_j["user_id"]):
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)

                locks = conn.execute("SELECT journey_id FROM seat_locks WHERE request_id = ? AND status = 'active'", (rid,)).fetchall()
                if len(locks) != 2:
                    conn.execute("ROLLBACK")
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Lock verification failed; swap aborted."}, corr)

                ts = iso_utc()
                tmp_seat = f"__SWAP_TMP__{secrets.token_hex(6)}"
                old_rec_seat, old_rec_type = rec_j["seat_number"], rec_j["seat_type"]
                old_req_seat, old_req_type = req_j["seat_number"], req_j["seat_type"]

                # Atomic 3-step swap respecting UNIQUE(service_id, travel_date, seat_number)
                conn.execute("UPDATE seat_assignments SET seat_number = ? WHERE journey_id = ?", (tmp_seat, rec_j["id"]))
                conn.execute(
                    """
                    UPDATE seat_assignments
                    SET seat_number = ?, seat_type = ?, assignment_version = assignment_version + 1, updated_at = ?
                    WHERE journey_id = ?
                    """,
                    (old_rec_seat, old_rec_type, ts, req_j["id"]),
                )
                conn.execute(
                    """
                    UPDATE seat_assignments
                    SET seat_number = ?, seat_type = ?, assignment_version = assignment_version + 1, updated_at = ?
                    WHERE journey_id = ?
                    """,
                    (old_req_seat, old_req_type, ts, rec_j["id"]),
                )
                conn.execute("UPDATE seat_locks SET status = 'consumed' WHERE request_id = ? AND status = 'active'", (rid,))
                conn.execute("UPDATE journeys SET willing_to_exchange = 0 WHERE id IN (?, ?)", (req_j["id"], rec_j["id"]))
                conn.execute(
                    """
                    UPDATE exchange_requests
                    SET status = 'completed',
                        completed_at = ?,
                        resolution_reason = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, f"Swap confirmed (app-managed): {old_rec_seat} ⇄ {old_req_seat}.", ts, rid),
                )
                add_history(conn, rid, "accepted", "completed", user["id"], "Atomic seat swap completed.")
                audit_log(conn, user["id"], "SEAT_SWAPPED", rid, corr, {"seats": [old_rec_seat, old_req_seat]})
                integrity = verify_integrity(conn)
                row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
                payload = {"ok": True, "request": serialize_request(conn, row, include_history=True), "integrity": integrity}
                self.store_idempotency(conn, user["id"], "POST", path, HTTPStatus.OK, payload)
                conn.execute("COMMIT")
            except Exception as exc:
                conn.execute("ROLLBACK")
                return self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Swap aborted safely: {exc}"}, corr)

        broadcast("state_changed", {"reason": "exchange_confirmed", "requestId": rid})
        return self.send_json(HTTPStatus.OK, payload, corr)

    # ------------------------- Admin Handlers -------------------------
    def _get_admin_overview(self, corr: str) -> None:
        with open_db() as conn:
            user = self.current_user(conn)
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            services = [row_to_service(r) for r in conn.execute("SELECT * FROM services ORDER BY id ASC").fetchall()]
            journeys = [serialize_journey(conn, r) for r in conn.execute(journey_query_base() + " ORDER BY j.created_at DESC").fetchall()]
            requests = [serialize_request(conn, r) for r in conn.execute("SELECT * FROM exchange_requests ORDER BY updated_at DESC").fetchall()]
            locks = [
                {
                    "id": l["id"],
                    "key": f"{l['service_id']}::{l['travel_date']}::{l['locked_seat']}",
                    "requestId": l["request_id"],
                    "lockedSeat": l["locked_seat"],
                    "journeyId": l["journey_id"],
                    "expiry": l["expiry"],
                    "status": l["status"],
                }
                for l in conn.execute("SELECT * FROM seat_locks WHERE status = 'active' ORDER BY created_at DESC").fetchall()
            ]
            events = [
                {
                    "id": e["id"],
                    "actorId": e["actor_id"],
                    "action": e["action"],
                    "entityId": e["entity_id"],
                    "correlationId": e["correlation_id"],
                    "metadata": json.loads(e["safe_metadata"]),
                    "timestamp": e["created_at"],
                }
                for e in conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 120").fetchall()
            ]
            counts = {s: 0 for s in ("pending", "accepted", "rejected", "unavailable", "withdrawn", "cancelled", "expired", "completed", "failed")}
            for r in requests:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            integrity = verify_integrity(conn)
            return self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "summary": {
                        "totalJourneys": len(journeys),
                        "willingCount": sum(1 for j in journeys if j["willingToExchange"]),
                        "activeLocks": len(locks),
                        "requests": counts,
                        "integrity": integrity,
                    },
                    "services": services,
                    "journeys": journeys,
                    "requests": requests,
                    "seatLocks": locks,
                    "auditEvents": events,
                },
                corr,
            )

    def _admin_release_lock(self, rid: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            req = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (rid,)).fetchone()
            if not req or req["status"] != "accepted":
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Request is not holding active locks."}, corr)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE seat_locks SET status = 'released' WHERE request_id = ? AND status = 'active'", (rid,))
            conn.execute("UPDATE exchange_requests SET status = 'cancelled', resolution_reason = 'Lock released by administrator.', updated_at = ? WHERE id = ?", (iso_utc(), rid))
            add_history(conn, rid, "accepted", "cancelled", user["id"], "Admin force-released seat locks.")
            audit_log(conn, user["id"], "ADMIN_FORCE_UNLOCK", rid, corr)
            reopened = restore_eligible_competing_requests(
                conn, req["service_id"], req["travel_date"], [req["requester_journey_id"], req["recipient_journey_id"]], user["id"], corr
            )
            conn.execute("COMMIT")
        broadcast("state_changed", {"reason": "admin_unlock"})
        return self.send_json(HTTPStatus.OK, {"ok": True, "reopenedIds": reopened}, corr)

    def _admin_delete_journey(self, jid: str, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            if conn.execute("SELECT 1 FROM seat_locks WHERE journey_id = ? AND status = 'active'", (jid,)).fetchone():
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Release active lock before deleting journey."}, corr)
            conn.execute("DELETE FROM journeys WHERE id = ?", (jid,))
            audit_log(conn, user["id"], "ADMIN_DELETED_JOURNEY", jid, corr)
        broadcast("state_changed", {"reason": "admin_delete"})
        return self.send_json(HTTPStatus.OK, {"ok": True}, corr)

    def _admin_clear_all(self, corr: str) -> None:
        with db_mutex, open_db() as conn:
            user = self.current_user(conn)
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM seat_locks")
            conn.execute("DELETE FROM request_status_history")
            conn.execute("DELETE FROM exchange_requests")
            conn.execute("DELETE FROM seat_assignments")
            conn.execute("DELETE FROM journeys")
            conn.execute("DELETE FROM idempotency_keys")
            audit_log(conn, user["id"], "ADMIN_CLEAR_DATA", "ALL", corr)
            conn.execute("COMMIT")
        broadcast("state_changed", {"reason": "admin_clear"})
        return self.send_json(HTTPStatus.OK, {"ok": True}, corr)

    def _get_admin_export_csv(self, corr: str) -> None:
        with open_db() as conn:
            user = self.current_user(conn)
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            rows = conn.execute(journey_query_base() + " ORDER BY j.created_at DESC").fetchall()
            lines = ["JourneyID,Service,Date,Passenger,From,To,Seat,Type,Preferred,Version,Willing,Source"]
            for r in rows:
                lines.append(
                    ",".join(
                        [
                            r["id"],
                            r["service_id"],
                            r["travel_date"],
                            str(r["display_name"]).replace(",", " "),
                            r["from_stop_name"],
                            r["to_stop_name"],
                            r["seat_number"],
                            r["seat_type"],
                            r["preferred_seat_type"],
                            str(r["assignment_version"]),
                            "Yes" if r["willing_to_exchange"] else "No",
                            r["source"],
                        ]
                    )
                )
        body = "\n".join(lines).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="seatmate-journeys.csv"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    init_db()
    local_ip = get_local_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), SeatmateHandler)
    print("\n============================================================")
    print("  Seatmate — Backend PRD v1.0 Server (SQLite + /api/v1)")
    print("============================================================")
    print(f"  Passenger Portal (local):   http://localhost:{PORT}")
    print(f"  Passenger Portal (LAN):     http://{local_ip}:{PORT}")
    print(f"  Admin Console:              http://localhost:{PORT}/admin")
    print(f"  Admin Credentials:          {ADMIN_EMAIL} / {ADMIN_PASSWORD}")
    print(f"  Database:                   {DB_FILE}")
    print("============================================================\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Seatmate server.")
        server.server_close()


if __name__ == "__main__":
    main()
