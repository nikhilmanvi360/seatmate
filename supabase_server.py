#!/usr/bin/env python3
"""
Seatmate — Supabase (PostgreSQL) Backend Server (`supabase_server.py`)
Zero external dependencies (Python 3 stdlib only).

Reads credentials from `.env`:
  - SUPABASE_URL
  - SUPABASE_ANON_KEY
  - SUPABASE_SERVICE_ROLE_KEY   (server-side only, never sent to browser)
  - ADMIN_EMAIL / ADMIN_PASSWORD

Uses:
  - Supabase Auth (`/auth/v1/*`) for email/password accounts & JWT tokens
  - Supabase PostgREST (`/rest/v1/*`) for CRUD & matching
  - PostgreSQL RPC functions (`accept_exchange_request`, `cancel_exchange_request`,
    `confirm_exchange_request`) for row-level atomic locks & swaps
  - Server-Sent Events (`/api/v1/events`) for instant multi-device UI refresh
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_dotenv(BASE_DIR / ".env")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
PORT = int(os.environ.get("PORT", "8080"))
BOOKING_PEPPER = os.environ.get("BOOKING_REF_PEPPER", "seatmate-dev-pepper")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@seatmate.local").lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
OPERATOR_API_KEY = os.environ.get("OPERATOR_API_KEY", "")

SEAT_TYPES = ["Window", "Aisle", "Front", "Lower Berth", "Upper Berth"]

sse_clients: list[queue.Queue[str]] = []
sse_lock = threading.Lock()
admin_tokens: set[str] = set()

# Sliding-window in-memory rate limiter (upgrade #7)
_rate_buckets: dict[str, list[float]] = {}
_rate_lock = threading.Lock()


def check_rate_limit(bucket_key: str, limit: int, window_sec: float = 60.0) -> tuple[bool, int]:
    now = time.monotonic()
    cutoff = now - window_sec
    with _rate_lock:
        hits = [t for t in _rate_buckets.get(bucket_key, []) if t > cutoff]
        if len(hits) >= limit:
            retry_after = max(1, int(window_sec - (now - hits[0])))
            _rate_buckets[bucket_key] = hits
            return False, retry_after
        hits.append(now)
        _rate_buckets[bucket_key] = hits
        if len(_rate_buckets) > 2000:
            for k in list(_rate_buckets.keys()):
                if not _rate_buckets[k] or _rate_buckets[k][-1] <= cutoff:
                    _rate_buckets.pop(k, None)
    return True, 0

# Short-lived server caches to eliminate redundant Supabase HTTPS round-trips on login/refresh
_auth_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_auth_cache_lock = threading.Lock()
_lookup_cache: tuple[float, Any] | None = None
_lookup_cache_lock = threading.Lock()
AUTH_CACHE_TTL = 60.0
LOOKUP_CACHE_TTL = 3.0


def invalidate_lookup_cache() -> None:
    global _lookup_cache
    with _lookup_cache_lock:
        _lookup_cache = None


def iso_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_corr() -> str:
    return f"CORR-{secrets.token_hex(4).upper()}"


def tokenize_booking_ref(ref: str) -> str | None:
    cleaned = ref.strip().upper()
    if not cleaned:
        return None
    return hmac.new(BOOKING_PEPPER.encode("utf-8"), cleaned.encode("utf-8"), hashlib.sha256).hexdigest()


def sb_request(
    method: str,
    path: str,
    body: Any = None,
    *,
    service_role: bool = True,
    bearer_token: str | None = None,
    prefer: str | None = None,
) -> tuple[int, Any]:
    url = f"{SUPABASE_URL}{path}"
    api_key = SUPABASE_SERVICE_ROLE_KEY if service_role else SUPABASE_ANON_KEY
    headers = {
        "apikey": api_key,
        "Content-Type": "application/json",
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    if prefer:
        headers["Prefer"] = prefer

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"message": raw or str(e)}


def broadcast(event_type: str, payload: dict[str, Any] | None = None) -> None:
    invalidate_lookup_cache()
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


def audit(actor_id: str | None, action: str, entity_id: str, corr_id: str, meta: dict[str, Any] | None = None) -> None:
    sb_request(
        "POST",
        "/rest/v1/audit_events",
        {
            "actor_id": actor_id,
            "action": action,
            "entity_id": str(entity_id),
            "correlation_id": corr_id,
            "safe_metadata": meta or {},
        },
        prefer="return=minimal",
    )


def get_idempotency(user_id: str, idem_key: str, method: str, path: str) -> tuple[int, dict[str, Any]] | None:
    if not idem_key or not user_id:
        return None
    q = (
        f"/rest/v1/idempotency_keys?"
        f"user_id=eq.{urllib.parse.quote(user_id)}"
        f"&idem_key=eq.{urllib.parse.quote(idem_key)}"
        f"&method=eq.{urllib.parse.quote(method)}"
        f"&path=eq.{urllib.parse.quote(path)}"
        f"&select=status_code,response_body&limit=1"
    )
    st, rows = sb_request("GET", q)
    if st == 200 and isinstance(rows, list) and rows:
        return int(rows[0]["status_code"]), rows[0]["response_body"]
    return None


def save_idempotency(user_id: str, idem_key: str, method: str, path: str, status_code: int, body: dict[str, Any]) -> None:
    if not idem_key or not user_id:
        return
    sb_request(
        "POST",
        "/rest/v1/idempotency_keys",
        {
            "user_id": user_id,
            "idem_key": idem_key,
            "method": method,
            "path": path,
            "status_code": int(status_code),
            "response_body": body,
        },
        prefer="resolution=merge-duplicates,return=minimal",
    )


def sweep_expired_locks() -> int:
    """Marks overdue accepted exchanges expired, releases locks, and reopens eligible competing requests (upgrade #2)."""
    now_str = iso_utc()
    st, overdue = sb_request(
        "GET",
        f"/rest/v1/exchange_requests?status=eq.accepted&expires_at=lte.{urllib.parse.quote(now_str)}&select=id,service_id,travel_date,requester_journey_id,recipient_journey_id",
    )
    if st != 200 or not isinstance(overdue, list) or not overdue:
        return 0
    expired_count = 0
    for r in overdue:
        rid = r["id"]
        sb_request("PATCH", f"/rest/v1/seat_locks?request_id=eq.{urllib.parse.quote(rid)}&status=eq.active", {"status": "expired"})
        sb_request(
            "PATCH",
            f"/rest/v1/exchange_requests?id=eq.{urllib.parse.quote(rid)}&status=eq.accepted",
            {"status": "expired", "resolution_reason": "Hold expired before final confirmation. Seat locks released."},
        )
        sb_request(
            "POST",
            "/rest/v1/request_status_history",
            {"request_id": rid, "from_status": "accepted", "to_status": "expired", "actor_id": None, "reason": "Automatic hold expiration."},
            prefer="return=minimal",
        )
        corr = f"EXP-{secrets.token_hex(3).upper()}"
        audit(None, "LOCK_EXPIRED", rid, corr, {"serviceId": r["service_id"]})
        # Reopen eligible competing unavailable requests
        _, unavail = sb_request(
            "GET",
            f"/rest/v1/exchange_requests?status=eq.unavailable&service_id=eq.{urllib.parse.quote(r['service_id'])}&travel_date=eq.{urllib.parse.quote(r['travel_date'])}&select=id,requester_journey_id,recipient_journey_id",
        )
        touched = {r["requester_journey_id"], r["recipient_journey_id"]}
        for u in (unavail or []):
            if u["requester_journey_id"] in touched or u["recipient_journey_id"] in touched:
                _, locked = sb_request(
                    "GET",
                    f"/rest/v1/seat_locks?status=eq.active&journey_id=in.({u['requester_journey_id']},{u['recipient_journey_id']})&select=id&limit=1",
                )
                if not locked:
                    sb_request(
                        "PATCH",
                        f"/rest/v1/exchange_requests?id=eq.{u['id']}&status=eq.unavailable",
                        {"status": "pending", "resolution_reason": "Reopened: competing seat lock expired."},
                    )
                    audit(None, "REQUEST_REOPENED", u["id"], corr, {"expiredRequest": rid})
        expired_count += 1
    if expired_count:
        broadcast("state_changed", {"reason": "lock_expired", "count": expired_count})
    return expired_count


def start_lock_expiry_sweeper(interval_sec: int = 30) -> None:
    def _loop() -> None:
        while True:
            time.sleep(interval_sec)
            try:
                sweep_expired_locks()
            except Exception:
                pass
    t = threading.Thread(target=_loop, name="lock-expiry-sweeper", daemon=True)
    t.start()


def get_auth_user(auth_header: str) -> dict[str, Any] | None:
    if not auth_header.startswith("Bearer "):
        return None
    tok = auth_header[7:].strip()
    if not tok:
        return None
    if tok in admin_tokens:
        return {"id": None, "email": ADMIN_EMAIL, "displayName": "Operations Admin", "role": "admin"}

    now = time.monotonic()
    with _auth_cache_lock:
        cached = _auth_cache.get(tok)
        if cached and cached[0] > now:
            return cached[1]

    st, data = sb_request("GET", "/auth/v1/user", service_role=False, bearer_token=tok)
    if st != 200 or not isinstance(data, dict) or not data.get("id"):
        return None
    auth_uid = data["id"]
    _, rows = sb_request(
        "GET",
        f"/rest/v1/users?auth_subject=eq.{urllib.parse.quote(auth_uid)}&select=id,email,display_name,role,status,created_at",
    )
    if isinstance(rows, list) and rows:
        u = rows[0]
        user_obj = {
            "id": u["id"],
            "email": u["email"],
            "displayName": u["display_name"],
            "role": u["role"],
            "status": u["status"],
            "createdAt": u["created_at"],
        }
        with _auth_cache_lock:
            _auth_cache[tok] = (now + AUTH_CACHE_TTL, user_obj)
        return user_obj
    return None


def segments_overlap(a_from: int, a_to: int, b_from: int, b_to: int) -> tuple[bool, int, int]:
    start = max(a_from, b_from)
    end = min(a_to, b_to)
    return start < end, start, end


def mask_display_name(name: str) -> str:
    parts = str(name or "Passenger").strip().split()
    masked = []
    for p in parts:
        if len(p) <= 2:
            masked.append(p[0] + "*")
        else:
            masked.append(p[0] + "*" * min(4, len(p) - 2) + p[-1])
    return " ".join(masked)


def incentive_points(seat_type: str) -> int:
    return {"Window": 100, "Lower Berth": 100, "Front": 60, "Aisle": 40, "Upper Berth": 40}.get(seat_type, 50)


def eval_pref(req_seat: str, req_pref: str, tgt_seat: str, tgt_pref: str) -> dict[str, Any]:
    a = tgt_seat == req_pref
    b = req_seat == tgt_pref
    if a and b:
        return {"level": "mutual", "score": 100, "label": "Mutual Match"}
    if a:
        return {"level": "one-way", "score": 75, "label": "Matches Your Preference"}
    if b:
        return {"level": "reverse", "score": 50, "label": "Matches Their Preference"}
    return {"level": "none", "score": 0, "label": "Different Type"}


def serialize_journey_row(j: dict[str, Any], svc_map: dict[str, Any], user_map: dict[str, Any], sa_map: dict[str, Any], active_locks_by_j: dict[str, Any]) -> dict[str, Any]:
    sa = sa_map.get(j["id"], {})
    svc = svc_map.get(j["service_id"], {})
    usr = user_map.get(j["user_id"], {})
    lock = active_locks_by_j.get(j["id"])
    return {
        "id": j["id"],
        "userId": j["user_id"],
        "displayName": usr.get("display_name", "Passenger"),
        "serviceId": j["service_id"],
        "serviceName": svc.get("name", j["service_id"]),
        "transportType": svc.get("transport_type"),
        "operator": svc.get("operator"),
        "travelDate": j["travel_date"],
        "fromStopId": j["from_stop_index"],
        "toStopId": j["to_stop_index"],
        "fromStopName": j["from_stop_name"],
        "toStopName": j["to_stop_name"],
        "preferredSeatType": j["preferred_seat_type"],
        "willingToExchange": bool(j["willing_to_exchange"]),
        "seatNumber": sa.get("seat_number", ""),
        "seatType": sa.get("seat_type", ""),
        "assignmentVersion": sa.get("assignment_version", 1),
        "source": j.get("source", "app_managed"),
        "isLocked": lock is not None,
        "activeLock": lock,
        "createdAt": j["created_at"],
    }


def load_lookups() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    global _lookup_cache
    now = time.monotonic()
    with _lookup_cache_lock:
        if _lookup_cache and _lookup_cache[0] > now:
            return _lookup_cache[1]

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_svc = ex.submit(sb_request, "GET", "/rest/v1/services?select=*")
        f_usr = ex.submit(sb_request, "GET", "/rest/v1/users?select=id,display_name,email,role")
        f_sa = ex.submit(sb_request, "GET", "/rest/v1/seat_assignments?select=*")
        f_lck = ex.submit(sb_request, "GET", "/rest/v1/seat_locks?status=eq.active&select=*")
        _, services = f_svc.result()
        _, users = f_usr.result()
        _, assignments = f_sa.result()
        _, locks = f_lck.result()

    svc_map = {s["id"]: s for s in (services if isinstance(services, list) else [])}
    user_map = {u["id"]: u for u in (users if isinstance(users, list) else [])}
    sa_map = {a["journey_id"]: a for a in (assignments if isinstance(assignments, list) else [])}
    lock_list = locks if isinstance(locks, list) else []
    lock_by_j = {l["journey_id"]: {"id": l["id"], "requestId": l["request_id"], "lockedSeat": l["locked_seat"], "expiry": l["expires_at"]} for l in lock_list}
    result = (svc_map, user_map, sa_map, lock_by_j, lock_list)
    with _lookup_cache_lock:
        _lookup_cache = (now + LOOKUP_CACHE_TTL, result)
    return result


class SupabaseSeatmateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}")

    def send_json(self, status: int, data: dict[str, Any], corr: str | None = None) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if corr:
            self.send_header("X-Correlation-Id", corr)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def safe_read_json(self, corr: str) -> dict[str, Any] | None:
        try:
            return self.read_json()
        except Exception:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON request body."}, corr)
            return None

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
        self.end_headers()
        self.wfile.write(data)

    def handle_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with sse_lock:
            sse_clients.append(q)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    self.wfile.write(q.get(timeout=20).encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except OSError:
            pass
        finally:
            with sse_lock:
                if q in sse_clients:
                    sse_clients.remove(q)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        corr = make_corr()

        if path == "/api/v1/health":
            return self.send_json(HTTPStatus.OK, {"ok": True, "backend": "supabase", "time": iso_utc(), "features": ["idempotency", "expiry_sweeper", "rate_limit", "operator_api", "group_swap"]}, corr)

        if path == "/api/v1/realtime-config":
            # Safe public config only (never exposes service-role key) — upgrade #7
            return self.send_json(HTTPStatus.OK, {"ok": True, "supabaseUrl": SUPABASE_URL, "supabaseAnonKey": SUPABASE_ANON_KEY}, corr)

        if path == "/api/v1/events":
            return self.handle_sse()

        if path == "/api/v1/services":
            st, rows = sb_request("GET", "/rest/v1/services?order=id.asc&select=*")
            if st != 200 or not isinstance(rows, list):
                err_msg = rows.get("message") if isinstance(rows, dict) else str(rows)
                print(f"[ERROR] /api/v1/services Supabase returned {st}: {err_msg}")
                return self.send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"ok": False, "error": f"Supabase error ({st}): {err_msg}", "seatTypes": SEAT_TYPES},
                    corr,
                )
            svcs = [
                {
                    "id": r["id"],
                    "operator": r["operator"],
                    "transportType": r["transport_type"],
                    "serviceNumber": r["service_number"],
                    "name": r["name"],
                    "orderedStops": r["ordered_stops"],
                    "seatLayout": r["seat_layout"],
                    "source": r["source"],
                }
                for r in rows
            ]
            return self.send_json(HTTPStatus.OK, {"ok": True, "services": svcs, "seatTypes": SEAT_TYPES}, corr)

        if path == "/api/v1/me":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            return self.send_json(HTTPStatus.OK, {"ok": True, "user": user}, corr)

        if path == "/api/v1/me/journeys":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, _ = load_lookups()
            _, rows = sb_request("GET", f"/rest/v1/journeys?user_id=eq.{user['id']}&order=created_at.desc&select=*")
            journeys = [serialize_journey_row(j, svc_map, user_map, sa_map, lock_by_j) for j in (rows or [])]
            return self.send_json(HTTPStatus.OK, {"ok": True, "journeys": journeys}, corr)

        m = re.fullmatch(r"/api/v1/journeys/([^/]+)/matches", path)
        if m:
            jid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, _ = load_lookups()
            _, jrows = sb_request("GET", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}&select=*")
            if not jrows:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            me_j = jrows[0]
            if me_j["user_id"] != user["id"] and user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)
            me_sa = sa_map.get(jid, {})
            stops = svc_map.get(me_j["service_id"], {}).get("ordered_stops", [])
            _, cands = sb_request(
                "GET",
                f"/rest/v1/journeys?service_id=eq.{urllib.parse.quote(me_j['service_id'])}&travel_date=eq.{urllib.parse.quote(me_j['travel_date'])}&willing_to_exchange=eq.true&id=neq.{urllib.parse.quote(jid)}&select=*",
            )
            _, reqs = sb_request("GET", "/rest/v1/exchange_requests?status=in.(pending,accepted,unavailable)&select=*")
            matches = []
            for other in (cands or []):
                ok, s_i, e_i = segments_overlap(me_j["from_stop_index"], me_j["to_stop_index"], other["from_stop_index"], other["to_stop_index"])
                if not ok:
                    continue
                o_sa = sa_map.get(other["id"], {})
                pref = eval_pref(me_sa.get("seat_type", ""), me_j["preferred_seat_type"], o_sa.get("seat_type", ""), other["preferred_seat_type"])
                if pref["level"] == "none":
                    continue
                existing = next(
                    (
                        r for r in (reqs or [])
                        if (r["requester_journey_id"] == jid and r["recipient_journey_id"] == other["id"])
                        or (r["requester_journey_id"] == other["id"] and r["recipient_journey_id"] == jid)
                    ),
                    None,
                )
                o_ser = serialize_journey_row(other, svc_map, user_map, sa_map, lock_by_j)
                # Privacy layer: mask name until a request is accepted or completed
                revealed = bool(existing and existing["status"] in ("accepted", "completed"))
                if not revealed and user["role"] != "admin":
                    o_ser["displayName"] = mask_display_name(o_ser["displayName"])
                matches.append({
                    "journey": o_ser,
                    "overlap": {"overlapFrom": stops[s_i] if stops else "", "overlapTo": stops[e_i] if stops else "", "overlapLegs": e_i - s_i},
                    "preference": pref,
                    "incentivePoints": incentive_points(me_sa.get("seat_type", "")),
                    "existingRequest": {"id": existing["id"], "status": existing["status"]} if existing else None,
                })
            matches.sort(key=lambda x: (1 if x["journey"]["isLocked"] else 0, -x["preference"]["score"], -x["overlap"]["overlapLegs"]))
            return self.send_json(HTTPStatus.OK, {"ok": True, "matches": matches}, corr)

        m = re.fullmatch(r"/api/v1/journeys/([^/]+)/chain-matches", path)
        if m:
            # 3-Way Chain Swap Cycle Detector (A wants B's seat, B wants C's seat, C wants A's seat)
            jid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, _ = load_lookups()
            _, jrows = sb_request("GET", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}&select=*")
            if not jrows:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            me_j = jrows[0]
            if me_j["user_id"] != user["id"] and user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)
            me_sa = sa_map.get(jid, {})
            _, cands = sb_request(
                "GET",
                f"/rest/v1/journeys?service_id=eq.{urllib.parse.quote(me_j['service_id'])}&travel_date=eq.{urllib.parse.quote(me_j['travel_date'])}&willing_to_exchange=eq.true&id=neq.{urllib.parse.quote(jid)}&select=*",
            )
            eligible = [c for c in (cands or []) if c["id"] not in lock_by_j and segments_overlap(me_j["from_stop_index"], me_j["to_stop_index"], c["from_stop_index"], c["to_stop_index"])[0]]
            chains = []
            seen_cycles: set[tuple[str, str]] = set()
            for b in eligible:
                b_sa = sa_map.get(b["id"], {})
                if b_sa.get("seat_type") != me_j["preferred_seat_type"]:
                    continue
                for c in eligible:
                    if c["id"] == b["id"]:
                        continue
                    c_sa = sa_map.get(c["id"], {})
                    if c_sa.get("seat_type") != b["preferred_seat_type"]:
                        continue
                    if me_sa.get("seat_type") != c["preferred_seat_type"]:
                        continue
                    if not segments_overlap(b["from_stop_index"], b["to_stop_index"], c["from_stop_index"], c["to_stop_index"])[0]:
                        continue
                    key = (b["id"], c["id"])
                    if key in seen_cycles:
                        continue
                    seen_cycles.add(key)
                    chains.append({
                        "legs": [
                            {"role": "You", "seatNumber": me_sa.get("seat_number"), "seatType": me_sa.get("seat_type"), "wants": me_j["preferred_seat_type"]},
                            {"role": mask_display_name(user_map.get(b["user_id"], {}).get("display_name", "Passenger")), "journeyId": b["id"], "seatNumber": b_sa.get("seat_number"), "seatType": b_sa.get("seat_type"), "wants": b["preferred_seat_type"]},
                            {"role": mask_display_name(user_map.get(c["user_id"], {}).get("display_name", "Passenger")), "journeyId": c["id"], "seatNumber": c_sa.get("seat_number"), "seatType": c_sa.get("seat_type"), "wants": c["preferred_seat_type"]},
                        ]
                    })
                    if len(chains) >= 5:
                        break
                if len(chains) >= 5:
                    break
            return self.send_json(HTTPStatus.OK, {"ok": True, "chains": chains}, corr)

        m = re.fullmatch(r"/api/v1/services/([^/]+)/seat-map", path)
        if m:
            sid = urllib.parse.unquote(m.group(1))
            tdate = (qs.get("travelDate") or [""])[0].strip()
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, _ = load_lookups()
            svc = svc_map.get(sid)
            if not svc:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Service not found."}, corr)
            q = f"/rest/v1/journeys?service_id=eq.{urllib.parse.quote(sid)}&select=*"
            if tdate:
                q += f"&travel_date=eq.{urllib.parse.quote(tdate)}"
            _, rows = sb_request("GET", q)
            seats = []
            for r in (rows or []):
                ser = serialize_journey_row(r, svc_map, user_map, sa_map, lock_by_j)
                seats.append({
                    "journeyId": ser["id"],
                    "isMine": r["user_id"] == user["id"],
                    "seatNumber": ser["seatNumber"],
                    "seatType": ser["seatType"],
                    "preferredSeatType": ser["preferredSeatType"],
                    "willingToExchange": ser["willingToExchange"],
                    "isLocked": ser["isLocked"],
                    "displayName": ser["displayName"] if (r["user_id"] == user["id"] or user["role"] == "admin") else "Occupied",
                })
            return self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": {
                        "id": svc["id"],
                        "name": svc["name"],
                        "orderedStops": svc["ordered_stops"],
                        "seatLayout": svc["seat_layout"],
                    },
                    "seats": seats,
                },
                corr,
            )

        if path == "/api/v1/operator/verify-ticket":
            # Restricted service-account endpoint for future carrier integration (upgrade #6)
            op_key = self.headers.get("X-Operator-Key", "").strip()
            user = get_auth_user(self.headers.get("Authorization", ""))
            key_ok = bool(OPERATOR_API_KEY) and hmac.compare_digest(op_key.encode("utf-8"), OPERATOR_API_KEY.encode("utf-8"))
            if not key_ok and (not user or user["role"] not in ("admin", "operator_service")):
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Operator service credentials required."}, corr)
            jid = str(body.get("journeyId", "")).strip()
            if not jid:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "journeyId is required."}, corr)
            st, res = sb_request("PATCH", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}", {"source": "operator_backed"}, prefer="return=representation")
            if st not in (200, 204) or not res:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            audit(None, "OPERATOR_TICKET_VERIFIED", jid, corr, {"source": "operator_backed"})
            broadcast("state_changed", {"reason": "operator_verified"})
            return self.send_json(HTTPStatus.OK, {"ok": True, "journeyId": jid, "source": "operator_backed"}, corr)

        if path == "/api/v1/exchange-requests/group":
            # Group / family seat swap request creator (upgrade #9)
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            pairs = body.get("pairs")
            if not isinstance(pairs, list) or len(pairs) < 2 or len(pairs) > 4:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Provide 2 to 4 seat pairs for a group swap."}, corr)
            note = str(body.get("note", "")).strip()
            group_tag = f"[GROUP-{secrets.token_hex(2).upper()}]"
            created = []
            for p in pairs:
                req_jid = str(p.get("requesterJourneyId", "")).strip()
                rec_jid = str(p.get("recipientJourneyId", "")).strip()
                if not req_jid or not rec_jid or req_jid == rec_jid:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Each pair must have two distinct journeys."}, corr)
                _, jrows = sb_request("GET", f"/rest/v1/journeys?id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
                _, sas = sb_request("GET", f"/rest/v1/seat_assignments?journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
                jmap = {j["id"]: j for j in (jrows or [])}
                smap = {s["journey_id"]: s for s in (sas or [])}
                rj, tj = jmap.get(req_jid), jmap.get(rec_jid)
                if not rj or not tj or rj["user_id"] != user["id"]:
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "All requester journeys must belong to your account."}, corr)
                if rj["service_id"] != tj["service_id"] or rj["travel_date"] != tj["travel_date"]:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Group swap pairs must share the same service and date."}, corr)
                _, locked = sb_request("GET", f"/rest/v1/seat_locks?status=eq.active&journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=id&limit=1")
                if locked:
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "One of the seats in the group is already locked."}, corr)
                st_r, rrows = sb_request(
                    "POST",
                    "/rest/v1/exchange_requests",
                    {
                        "service_id": rj["service_id"],
                        "travel_date": rj["travel_date"],
                        "requester_journey_id": req_jid,
                        "recipient_journey_id": rec_jid,
                        "requester_seat_snapshot": smap[req_jid]["seat_number"],
                        "requester_type_snapshot": smap[req_jid]["seat_type"],
                        "recipient_seat_snapshot": smap[rec_jid]["seat_number"],
                        "recipient_type_snapshot": smap[rec_jid]["seat_type"],
                        "status": "pending",
                        "note": f"{group_tag} {note}".strip(),
                    },
                    prefer="return=representation",
                )
                if st_r in (200, 201) and isinstance(rrows, list) and rrows:
                    created.append(rrows[0])
            audit(user["id"], "GROUP_REQUEST_CREATED", group_tag, corr, {"count": len(created)})
            broadcast("state_changed", {"reason": "group_request_created"})
            return self.send_json(HTTPStatus.CREATED, {"ok": True, "groupTag": group_tag, "requests": created}, corr)

        if path == "/api/v1/exchange-requests":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            allowed, retry = check_rate_limit(f"mut:{user['id']}", 60, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Rate limit exceeded. Retry in {retry}s."}, corr)
            idem_key = self.headers.get("Idempotency-Key", "").strip()
            cached = get_idempotency(user["id"], idem_key, "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            direction = (qs.get("direction") or ["all"])[0].strip().lower()
            svc_map, user_map, _, _, _ = load_lookups()
            _, jrows = sb_request("GET", "/rest/v1/journeys?select=*")
            j_map = {j["id"]: j for j in (jrows or [])}
            _, rrows = sb_request("GET", "/rest/v1/exchange_requests?order=updated_at.desc&select=*")
            out = []
            for r in (rrows or []):
                rj = j_map.get(r["requester_journey_id"], {})
                tj = j_map.get(r["recipient_journey_id"], {})
                is_in = tj.get("user_id") == user["id"]
                is_out = rj.get("user_id") == user["id"]
                if (direction == "incoming" and not is_in) or (direction == "outgoing" and not is_out) or (direction == "all" and not (is_in or is_out)):
                    continue
                stops = svc_map.get(r["service_id"], {}).get("ordered_stops", [])
                ok, s_i, e_i = segments_overlap(rj.get("from_stop_index", 0), rj.get("to_stop_index", 0), tj.get("from_stop_index", 0), tj.get("to_stop_index", 0))
                out.append({
                    "id": r["id"],
                    "serviceId": r["service_id"],
                    "travelDate": r["travel_date"],
                    "requesterJourneyId": r["requester_journey_id"],
                    "recipientJourneyId": r["recipient_journey_id"],
                    "requesterName": user_map.get(rj.get("user_id"), {}).get("display_name", "Passenger"),
                    "recipientName": user_map.get(tj.get("user_id"), {}).get("display_name", "Passenger"),
                    "requesterSeatSnapshot": r["requester_seat_snapshot"],
                    "requesterTypeSnapshot": r["requester_type_snapshot"],
                    "recipientSeatSnapshot": r["recipient_seat_snapshot"],
                    "recipientTypeSnapshot": r["recipient_type_snapshot"],
                    "status": r["status"],
                    "note": r["note"],
                    "resolutionReason": r["resolution_reason"],
                    "requestedAt": r["requested_at"],
                    "expiresAt": r["expires_at"],
                    "completedAt": r["completed_at"],
                    "overlap": {"compatible": ok, "overlapFrom": stops[s_i] if (ok and stops) else "", "overlapTo": stops[e_i] if (ok and stops) else ""},
                })
            return self.send_json(HTTPStatus.OK, {"ok": True, "requests": out}, corr)

        m = re.fullmatch(r"/api/v1/exchange-requests/([^/]+)", path)
        if m:
            rid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            _, rrows = sb_request("GET", f"/rest/v1/exchange_requests?id=eq.{urllib.parse.quote(rid)}&select=*")
            if not rrows:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Exchange request not found."}, corr)
            r = rrows[0]
            _, jowners = sb_request(
                "GET",
                f"/rest/v1/journeys?id=in.({r['requester_journey_id']},{r['recipient_journey_id']})&select=id,user_id",
            )
            owner_ids = {j["user_id"] for j in (jowners or [])}
            if user["role"] != "admin" and user["id"] not in owner_ids:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden."}, corr)
            _, hrows = sb_request("GET", f"/rest/v1/request_status_history?request_id=eq.{urllib.parse.quote(rid)}&order=id.asc&select=*")
            return self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "request": {
                        "id": r["id"],
                        "status": r["status"],
                        "resolutionReason": r["resolution_reason"],
                        "requestedAt": r["requested_at"],
                        "expiresAt": r["expires_at"],
                        "completedAt": r["completed_at"],
                        "history": [
                            {
                                "fromStatus": h["from_status"],
                                "toStatus": h["to_status"],
                                "actorId": h["actor_id"],
                                "reason": h["reason"],
                                "createdAt": h["created_at"],
                            }
                            for h in (hrows or [])
                        ],
                    },
                },
                corr,
            )

        if path == "/api/v1/admin/export.csv":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, _ = load_lookups()
            _, jrows = sb_request("GET", "/rest/v1/journeys?order=created_at.desc&select=*")
            lines = ["JourneyID,Service,Date,Passenger,From,To,Seat,Type,Preferred,Version,Willing,Locked,Source"]
            for j in (jrows or []):
                ser = serialize_journey_row(j, svc_map, user_map, sa_map, lock_by_j)
                lines.append(",".join([
                    ser["id"],
                    ser["serviceId"],
                    ser["travelDate"],
                    str(ser["displayName"]).replace(",", " "),
                    ser["fromStopName"],
                    ser["toStopName"],
                    ser["seatNumber"],
                    ser["seatType"],
                    ser["preferredSeatType"],
                    str(ser["assignmentVersion"]),
                    "Yes" if ser["willingToExchange"] else "No",
                    "Yes" if ser["isLocked"] else "No",
                    ser["source"],
                ]))
            csv_body = "\n".join(lines).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="seatmate-journeys.csv"')
            self.send_header("Content-Length", str(len(csv_body)))
            self.end_headers()
            self.wfile.write(csv_body)
            return

        if path == "/api/v1/admin/overview":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            svc_map, user_map, sa_map, lock_by_j, raw_locks = load_lookups()
            _, jrows = sb_request("GET", "/rest/v1/journeys?order=created_at.desc&select=*")
            j_map = {j["id"]: j for j in (jrows or [])}
            journeys = [serialize_journey_row(j, svc_map, user_map, sa_map, lock_by_j) for j in (jrows or [])]
            _, rrows = sb_request("GET", "/rest/v1/exchange_requests?order=updated_at.desc&select=*")
            requests = []
            counts = {s: 0 for s in ("pending", "accepted", "rejected", "unavailable", "withdrawn", "cancelled", "expired", "completed", "failed")}
            for r in (rrows or []):
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                rj = j_map.get(r["requester_journey_id"], {})
                tj = j_map.get(r["recipient_journey_id"], {})
                requests.append({
                    "id": r["id"],
                    "serviceId": r["service_id"],
                    "travelDate": r["travel_date"],
                    "requesterName": user_map.get(rj.get("user_id"), {}).get("display_name", "Passenger"),
                    "recipientName": user_map.get(tj.get("user_id"), {}).get("display_name", "Passenger"),
                    "requesterSeatSnapshot": r["requester_seat_snapshot"],
                    "recipientSeatSnapshot": r["recipient_seat_snapshot"],
                    "status": r["status"],
                    "note": r["note"],
                    "resolutionReason": r["resolution_reason"],
                    "requestedAt": r["requested_at"],
                })
            _, erows = sb_request("GET", "/rest/v1/audit_events?order=id.desc&limit=100&select=*")
            locks_out = [
                {"id": l["id"], "key": f"{l['service_id']}::{l['travel_date']}::{l['locked_seat']}", "requestId": l["request_id"], "lockedSeat": l["locked_seat"], "expiry": l["expires_at"]}
                for l in raw_locks
            ]
            svcs = [{"id": s["id"], "name": s["name"], "orderedStops": s["ordered_stops"], "seatLayout": s["seat_layout"]} for s in svc_map.values()]
            # Compute real duplicate-seat & duplicate-lock counts live
            seat_seen: set[tuple[str, str, str]] = set()
            dup_seats = 0
            for a in sa_map.values():
                k = (a.get("service_id", ""), a.get("travel_date", ""), str(a.get("seat_number", "")).upper())
                if k in seat_seen:
                    dup_seats += 1
                else:
                    seat_seen.add(k)
            lock_seen: set[tuple[str, str, str]] = set()
            dup_locks = 0
            for l in raw_locks:
                k = (l.get("service_id", ""), l.get("travel_date", ""), str(l.get("locked_seat", "")).upper())
                if k in lock_seen:
                    dup_locks += 1
                else:
                    lock_seen.add(k)
            return self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "summary": {
                        "totalJourneys": len(journeys),
                        "willingCount": sum(1 for j in journeys if j["willingToExchange"]),
                        "activeLocks": len(locks_out),
                        "requests": counts,
                        "integrity": {
                            "ok": dup_seats == 0 and dup_locks == 0,
                            "totalSeatsAssigned": len(sa_map),
                            "activeLockCount": len(locks_out),
                            "duplicateSeats": dup_seats,
                            "duplicateLocks": dup_locks,
                        },
                    },
                    "services": svcs,
                    "journeys": journeys,
                    "requests": requests,
                    "seatLocks": locks_out,
                    "auditEvents": [
                        {"id": e["id"], "action": e["action"], "entityId": e["entity_id"], "correlationId": e["correlation_id"], "metadata": e["safe_metadata"], "timestamp": e["created_at"]}
                        for e in (erows or [])
                    ],
                },
                corr,
            )

        if path in ("/", "/index.html"):
            return self.serve_static("index.html")
        if path in ("/admin", "/admin/", "/admin.html"):
            return self.serve_static("admin.html")
        if path.startswith("/api/"):
            return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found"}, corr)
        return self.serve_static(path)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = make_corr()
        body = self.safe_read_json(corr)
        if body is None:
            return
        if path == "/api/v1/me":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            display_name = str(body.get("displayName", "")).strip()
            if not display_name:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "displayName cannot be empty."}, corr)
            if user["id"]:
                st, res = sb_request("PATCH", f"/rest/v1/users?id=eq.{user['id']}", {"display_name": display_name}, prefer="return=representation")
                if st not in (200, 204):
                    return self.send_json(st, {"ok": False, "error": str(res)}, corr)
                audit(user["id"], "PROFILE_UPDATED", user["id"], corr, {"displayName": display_name})
            with _auth_cache_lock:
                _auth_cache.clear()
            invalidate_lookup_cache()
            return self.send_json(HTTPStatus.OK, {"ok": True, "user": {**user, "displayName": display_name}}, corr)
        m = re.fullmatch(r"/api/v1/journeys/([^/]+)/preference", path)
        if m:
            jid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            updates = {}
            if "preferredSeatType" in body:
                pt = str(body["preferredSeatType"])
                if pt not in SEAT_TYPES:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid seat type."}, corr)
                updates["preferred_seat_type"] = pt
            if "willingToExchange" in body:
                willing = bool(body["willingToExchange"])
                if not willing:
                    _, active = sb_request("GET", f"/rest/v1/seat_locks?journey_id=eq.{urllib.parse.quote(jid)}&status=eq.active&select=id")
                    if active:
                        return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Cannot opt out while seat is locked in an accepted exchange."}, corr)
                updates["willing_to_exchange"] = willing
            st, res = sb_request("PATCH", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}&user_id=eq.{user['id']}", updates, prefer="return=representation")
            if st not in (200, 204):
                return self.send_json(st, {"ok": False, "error": str(res)}, corr)
            if not res:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Journey not found or not owned by you."}, corr)
            broadcast("state_changed", {"reason": "preference_updated"})
            return self.send_json(HTTPStatus.OK, {"ok": True}, corr)
        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"}, corr)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = make_corr()
        body = self.safe_read_json(corr)
        if body is None:
            return

        if path == "/api/v1/admin/login":
            allowed, retry = check_rate_limit(f"auth:{self.client_address[0]}", 20, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Too many attempts. Retry in {retry}s."}, corr)
            email = str(body.get("email", "")).strip().lower()
            password = str(body.get("password", ""))
            email_ok = hmac.compare_digest(email.encode("utf-8"), ADMIN_EMAIL.encode("utf-8"))
            pass_ok = hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))
            if email_ok and pass_ok:
                tok = secrets.token_urlsafe(24)
                admin_tokens.add(tok)
                return self.send_json(HTTPStatus.OK, {"ok": True, "token": tok, "user": {"email": ADMIN_EMAIL, "role": "admin"}}, corr)
            return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid staff credentials."}, corr)

        if path == "/api/v1/auth/register":
            allowed, retry = check_rate_limit(f"auth:{self.client_address[0]}", 20, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Too many attempts. Retry in {retry}s."}, corr)
            email = str(body.get("email", "")).strip().lower()
            password = str(body.get("password", ""))
            display_name = str(body.get("displayName", "")).strip()
            st, auth_data = sb_request("POST", "/auth/v1/signup", {"email": email, "password": password}, service_role=False)
            if st not in (200, 201) or not isinstance(auth_data, dict):
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": auth_data.get("msg") or auth_data.get("error_description") or "Signup failed."}, corr)
            auth_user = auth_data.get("user") or {}
            auth_uid = auth_user.get("id")
            if not auth_uid:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Supabase did not return a user ID. Disable 'Confirm email' in Supabase Auth for instant sign-in."}, corr)
            ust, urows = sb_request(
                "POST",
                "/rest/v1/users",
                {"auth_subject": auth_uid, "email": email, "display_name": display_name, "role": "passenger"},
                prefer="return=representation",
            )
            if ust not in (200, 201) or not isinstance(urows, list) or not urows:
                return self.send_json(ust, {"ok": False, "error": str(urows)}, corr)
            token = auth_data.get("access_token")
            if not token:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Account created — please disable 'Confirm email' in Supabase Auth or confirm your email before signing in."}, corr)
            return self.send_json(HTTPStatus.CREATED, {"ok": True, "token": token, "user": {"id": urows[0]["id"], "email": email, "displayName": display_name, "role": "passenger"}}, corr)

        if path == "/api/v1/auth/login":
            allowed, retry = check_rate_limit(f"auth:{self.client_address[0]}", 25, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Too many attempts. Retry in {retry}s."}, corr)
            email = str(body.get("email", "")).strip().lower()
            password = str(body.get("password", ""))
            st, auth_data = sb_request("POST", "/auth/v1/token?grant_type=password", {"email": email, "password": password}, service_role=False)
            if st != 200 or not auth_data.get("access_token"):
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid email or password."}, corr)
            auth_uid = auth_data["user"]["id"]
            _, rows = sb_request("GET", f"/rest/v1/users?auth_subject=eq.{urllib.parse.quote(auth_uid)}&select=*")
            u = rows[0] if rows else {"id": auth_uid, "email": email, "display_name": email, "role": "passenger"}
            return self.send_json(HTTPStatus.OK, {"ok": True, "token": auth_data["access_token"], "user": {"id": u["id"], "email": u["email"], "displayName": u["display_name"], "role": u["role"]}}, corr)

        if path == "/api/v1/auth/logout":
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                tok = auth[7:].strip()
                admin_tokens.discard(tok)
                with _auth_cache_lock:
                    _auth_cache.pop(tok, None)
            return self.send_json(HTTPStatus.OK, {"ok": True}, corr)

        if path == "/api/v1/journeys":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            sid = str(body.get("serviceId", "")).strip().upper()
            _, svcs = sb_request("GET", f"/rest/v1/services?id=eq.{urllib.parse.quote(sid)}&select=*")
            if not svcs:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Service not found."}, corr)
            stops = svcs[0]["ordered_stops"]
            try:
                fi = next(i for i, s in enumerate(stops) if s.lower() == str(body.get("fromStop", "")).lower())
                ti = next(i for i, s in enumerate(stops) if s.lower() == str(body.get("toStop", "")).lower())
            except StopIteration:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid stop."}, corr)
            if fi >= ti:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Boarding must precede destination."}, corr)
            seat_num = str(body.get("seatNumber", "")).strip().upper()
            tdate = str(body.get("travelDate", "")).strip()
            seat_type = str(body.get("seatType", "")).strip()
            pref_type = str(body.get("preferredSeatType", "")).strip()
            if not seat_num or not tdate:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Seat number and travel date are required."}, corr)
            if seat_type not in SEAT_TYPES or pref_type not in SEAT_TYPES:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid seat type."}, corr)
            jst, jrows = sb_request(
                "POST",
                "/rest/v1/journeys",
                {
                    "user_id": user["id"],
                    "service_id": sid,
                    "travel_date": tdate,
                    "from_stop_index": fi,
                    "to_stop_index": ti,
                    "from_stop_name": stops[fi],
                    "to_stop_name": stops[ti],
                    "preferred_seat_type": body.get("preferredSeatType"),
                    "willing_to_exchange": bool(body.get("willingToExchange", True)),
                    "booking_ref_token": tokenize_booking_ref(str(body.get("bookingRef", ""))),
                    "source": "app_managed",
                },
                prefer="return=representation",
            )
            if jst not in (200, 201):
                return self.send_json(jst, {"ok": False, "error": str(jrows)}, corr)
            jid = jrows[0]["id"]
            ast, arows = sb_request(
                "POST",
                "/rest/v1/seat_assignments",
                {"journey_id": jid, "service_id": sid, "travel_date": tdate, "seat_number": seat_num, "seat_type": body.get("seatType")},
                prefer="return=representation",
            )
            if ast not in (200, 201):
                sb_request("DELETE", f"/rest/v1/journeys?id=eq.{jid}")
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Seat {seat_num} is already assigned on {sid} ({tdate})."}, corr)
            audit(user["id"], "JOURNEY_CREATED", jid, corr, {"serviceId": sid, "seat": seat_num})
            broadcast("state_changed", {"reason": "journey_created"})
            return self.send_json(HTTPStatus.CREATED, {"ok": True, "journey": {"id": jid}}, corr)

        if path == "/api/v1/operator/verify-ticket":
            # Restricted service-account endpoint for future carrier integration (upgrade #6)
            op_key = self.headers.get("X-Operator-Key", "").strip()
            user = get_auth_user(self.headers.get("Authorization", ""))
            key_ok = bool(OPERATOR_API_KEY) and hmac.compare_digest(op_key.encode("utf-8"), OPERATOR_API_KEY.encode("utf-8"))
            if not key_ok and (not user or user["role"] not in ("admin", "operator_service")):
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Operator service credentials required."}, corr)
            jid = str(body.get("journeyId", "")).strip()
            if not jid:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "journeyId is required."}, corr)
            st, res = sb_request("PATCH", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}", {"source": "operator_backed"}, prefer="return=representation")
            if st not in (200, 204) or not res:
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Journey not found."}, corr)
            audit(None, "OPERATOR_TICKET_VERIFIED", jid, corr, {"source": "operator_backed"})
            broadcast("state_changed", {"reason": "operator_verified"})
            return self.send_json(HTTPStatus.OK, {"ok": True, "journeyId": jid, "source": "operator_backed"}, corr)

        if path == "/api/v1/exchange-requests/group":
            # Group / family seat swap request creator (upgrade #9)
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            pairs = body.get("pairs")
            if not isinstance(pairs, list) or len(pairs) < 2 or len(pairs) > 4:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Provide 2 to 4 seat pairs for a group swap."}, corr)
            note = str(body.get("note", "")).strip()
            group_tag = f"[GROUP-{secrets.token_hex(2).upper()}]"
            created = []
            for p in pairs:
                req_jid = str(p.get("requesterJourneyId", "")).strip()
                rec_jid = str(p.get("recipientJourneyId", "")).strip()
                if not req_jid or not rec_jid or req_jid == rec_jid:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Each pair must have two distinct journeys."}, corr)
                _, jrows = sb_request("GET", f"/rest/v1/journeys?id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
                _, sas = sb_request("GET", f"/rest/v1/seat_assignments?journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
                jmap = {j["id"]: j for j in (jrows or [])}
                smap = {s["journey_id"]: s for s in (sas or [])}
                rj, tj = jmap.get(req_jid), jmap.get(rec_jid)
                if not rj or not tj or rj["user_id"] != user["id"]:
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "All requester journeys must belong to your account."}, corr)
                if rj["service_id"] != tj["service_id"] or rj["travel_date"] != tj["travel_date"]:
                    return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Group swap pairs must share the same service and date."}, corr)
                _, locked = sb_request("GET", f"/rest/v1/seat_locks?status=eq.active&journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=id&limit=1")
                if locked:
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "One of the seats in the group is already locked."}, corr)
                st_r, rrows = sb_request(
                    "POST",
                    "/rest/v1/exchange_requests",
                    {
                        "service_id": rj["service_id"],
                        "travel_date": rj["travel_date"],
                        "requester_journey_id": req_jid,
                        "recipient_journey_id": rec_jid,
                        "requester_seat_snapshot": smap[req_jid]["seat_number"],
                        "requester_type_snapshot": smap[req_jid]["seat_type"],
                        "recipient_seat_snapshot": smap[rec_jid]["seat_number"],
                        "recipient_type_snapshot": smap[rec_jid]["seat_type"],
                        "status": "pending",
                        "note": f"{group_tag} {note}".strip(),
                    },
                    prefer="return=representation",
                )
                if st_r in (200, 201) and isinstance(rrows, list) and rrows:
                    created.append(rrows[0])
            audit(user["id"], "GROUP_REQUEST_CREATED", group_tag, corr, {"count": len(created)})
            broadcast("state_changed", {"reason": "group_request_created"})
            return self.send_json(HTTPStatus.CREATED, {"ok": True, "groupTag": group_tag, "requests": created}, corr)

        if path == "/api/v1/exchange-requests":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            allowed, retry = check_rate_limit(f"mut:{user['id']}", 60, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Rate limit exceeded. Retry in {retry}s."}, corr)
            idem_key = self.headers.get("Idempotency-Key", "").strip()
            cached = get_idempotency(user["id"], idem_key, "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            req_jid = str(body.get("requesterJourneyId", "")).strip()
            rec_jid = str(body.get("recipientJourneyId", "")).strip()
            if not req_jid or not rec_jid:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both requesterJourneyId and recipientJourneyId are required."}, corr)
            if req_jid == rec_jid:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cannot request an exchange with your own seat."}, corr)
            _, jrows = sb_request("GET", f"/rest/v1/journeys?id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
            _, sas = sb_request("GET", f"/rest/v1/seat_assignments?journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=*")
            jmap = {j["id"]: j for j in (jrows or [])}
            smap = {s["journey_id"]: s for s in (sas or [])}
            rj, tj = jmap.get(req_jid), jmap.get(rec_jid)
            if not rj or not tj or rj["user_id"] != user["id"]:
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid or unauthorized journey."}, corr)
            if rj["service_id"] != tj["service_id"] or rj["travel_date"] != tj["travel_date"]:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both journeys must use the same service and travel date."}, corr)
            ok_seg, _, _ = segments_overlap(rj["from_stop_index"], rj["to_stop_index"], tj["from_stop_index"], tj["to_stop_index"])
            if not ok_seg:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Journey segments do not overlap."}, corr)
            if not rj["willing_to_exchange"] or not tj["willing_to_exchange"]:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Both passengers must be opted in to exchange."}, corr)
            _, active_locks = sb_request("GET", f"/rest/v1/seat_locks?status=eq.active&journey_id=in.({urllib.parse.quote(req_jid)},{urllib.parse.quote(rec_jid)})&select=id")
            if active_locks:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "One of the seats is currently locked for another exchange."}, corr)
            _, dup = sb_request("GET", f"/rest/v1/exchange_requests?status=in.(pending,accepted)&requester_journey_id=eq.{urllib.parse.quote(req_jid)}&recipient_journey_id=eq.{urllib.parse.quote(rec_jid)}&select=id")
            if dup:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "An active request already exists for this seat."}, corr)
            st, rows = sb_request(
                "POST",
                "/rest/v1/exchange_requests",
                {
                    "service_id": rj["service_id"],
                    "travel_date": rj["travel_date"],
                    "requester_journey_id": req_jid,
                    "recipient_journey_id": rec_jid,
                    "requester_seat_snapshot": smap[req_jid]["seat_number"],
                    "requester_type_snapshot": smap[req_jid]["seat_type"],
                    "recipient_seat_snapshot": smap[rec_jid]["seat_number"],
                    "recipient_type_snapshot": smap[rec_jid]["seat_type"],
                    "status": "pending",
                    "note": str(body.get("note", "")).strip(),
                },
                prefer="return=representation",
            )
            if st not in (200, 201):
                return self.send_json(st, {"ok": False, "error": str(rows)}, corr)
            audit(user["id"], "REQUEST_CREATED", rows[0]["id"], corr, {"serviceId": rj["service_id"]})
            payload_out = {"ok": True, "request": rows[0]}
            save_idempotency(user["id"], idem_key, "POST", path, HTTPStatus.CREATED, payload_out)
            broadcast("state_changed", {"reason": "request_created"})
            return self.send_json(HTTPStatus.CREATED, payload_out, corr)

        m = re.fullmatch(r"/api/v1/exchange-requests/([^/]+)/(accept|reject|withdraw|cancel|confirm)", path)
        if m:
            rid, action = urllib.parse.unquote(m.group(1)), m.group(2)
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user:
                return self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authentication required."}, corr)
            allowed, retry = check_rate_limit(f"mut:{user['id']}", 60, 60.0)
            if not allowed:
                return self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": f"Rate limit exceeded. Retry in {retry}s."}, corr)
            idem_key = self.headers.get("Idempotency-Key", "").strip()
            cached = get_idempotency(user["id"], idem_key, "POST", path)
            if cached:
                return self.send_json(cached[0], cached[1], corr)
            if action == "accept":
                st, res = sb_request("POST", "/rest/v1/rpc/accept_exchange_request", {"p_request_id": rid, "p_actor_user_id": user["id"]})
            elif action == "cancel":
                st, res = sb_request("POST", "/rest/v1/rpc/cancel_exchange_request", {"p_request_id": rid, "p_actor_user_id": user["id"]})
            elif action == "confirm":
                st, res = sb_request("POST", "/rest/v1/rpc/confirm_exchange_request", {"p_request_id": rid, "p_actor_user_id": user["id"]})
            elif action in ("reject", "withdraw"):
                _, rchk = sb_request("GET", f"/rest/v1/exchange_requests?id=eq.{urllib.parse.quote(rid)}&select=id,status,requester_journey_id,recipient_journey_id")
                if not rchk:
                    return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Request not found."}, corr)
                r0 = rchk[0]
                target_jid = r0["recipient_journey_id"] if action == "reject" else r0["requester_journey_id"]
                _, jchk = sb_request("GET", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(target_jid)}&select=user_id")
                if not jchk or jchk[0]["user_id"] != user["id"]:
                    return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"Only the {'recipient' if action == 'reject' else 'requester'} can {action} this request."}, corr)
                allowed_statuses = "eq.pending" if action == "reject" else "in.(pending,unavailable)"
                new_status = "rejected" if action == "reject" else "withdrawn"
                st, res = sb_request("PATCH", f"/rest/v1/exchange_requests?id=eq.{urllib.parse.quote(rid)}&status={allowed_statuses}", {"status": new_status, "resolution_reason": f"{new_status.title()} by user."}, prefer="return=representation")
                if st in (200, 204) and not res:
                    return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"Cannot {action} request with status '{r0['status']}'."}, corr)
            if st not in (200, 201, 204):
                err_msg = res.get("message") if isinstance(res, dict) else str(res)
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": err_msg}, corr)
            audit(user["id"], f"REQUEST_{action.upper()}", rid, corr)
            payload_out = {"ok": True, "result": res}
            save_idempotency(user["id"], idem_key, "POST", path, HTTPStatus.OK, payload_out)
            broadcast("state_changed", {"reason": f"request_{action}"})
            return self.send_json(HTTPStatus.OK, payload_out, corr)

        m = re.fullmatch(r"/api/v1/admin/locks/([^/]+)/release", path)
        if m:
            rid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            sb_request("PATCH", f"/rest/v1/seat_locks?request_id=eq.{urllib.parse.quote(rid)}&status=eq.active", {"status": "released"})
            st, res = sb_request("PATCH", f"/rest/v1/exchange_requests?id=eq.{urllib.parse.quote(rid)}&status=eq.accepted", {"status": "cancelled", "resolution_reason": "Lock released by administrator."}, prefer="return=representation")
            if st not in (200, 204) or not res:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Request is not holding active locks."}, corr)
            r0 = res[0]
            # Reopen eligible competing unavailable requests
            _, unavail = sb_request(
                "GET",
                f"/rest/v1/exchange_requests?status=eq.unavailable&service_id=eq.{urllib.parse.quote(r0['service_id'])}&travel_date=eq.{urllib.parse.quote(r0['travel_date'])}&select=id,requester_journey_id,recipient_journey_id",
            )
            reopened = []
            touched = {r0["requester_journey_id"], r0["recipient_journey_id"]}
            for u in (unavail or []):
                if u["requester_journey_id"] in touched or u["recipient_journey_id"] in touched:
                    sb_request("PATCH", f"/rest/v1/exchange_requests?id=eq.{u['id']}", {"status": "pending", "resolution_reason": "Reopened after administrator released competing lock."})
                    reopened.append(u["id"])
            audit(None, "ADMIN_FORCE_UNLOCK", rid, corr, {"reopenedCount": len(reopened)})
            broadcast("state_changed", {"reason": "admin_unlock"})
            return self.send_json(HTTPStatus.OK, {"ok": True, "reopenedIds": reopened}, corr)

        if path == "/api/v1/admin/clear-all":
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden"}, corr)
            for tbl in ("seat_locks", "request_status_history", "exchange_requests", "seat_assignments", "journeys"):
                sb_request("DELETE", f"/rest/v1/{tbl}?id=not.is.null" if tbl != "seat_assignments" else "/rest/v1/seat_assignments?journey_id=not.is.null")
            broadcast("state_changed", {"reason": "admin_clear"})
            return self.send_json(HTTPStatus.OK, {"ok": True}, corr)

        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"}, corr)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        corr = make_corr()
        m = re.fullmatch(r"/api/v1/admin/journeys/([^/]+)", path)
        if m:
            jid = urllib.parse.unquote(m.group(1))
            user = get_auth_user(self.headers.get("Authorization", ""))
            if not user or user["role"] != "admin":
                return self.send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Administrator access required."}, corr)
            _, active = sb_request("GET", f"/rest/v1/seat_locks?journey_id=eq.{urllib.parse.quote(jid)}&status=eq.active&select=id")
            if active:
                return self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Release active seat lock before removing this journey."}, corr)
            st, res = sb_request("DELETE", f"/rest/v1/journeys?id=eq.{urllib.parse.quote(jid)}")
            if st not in (200, 204):
                return self.send_json(st, {"ok": False, "error": str(res)}, corr)
            audit(None, "ADMIN_DELETED_JOURNEY", jid, corr)
            broadcast("state_changed", {"reason": "admin_delete"})
            return self.send_json(HTTPStatus.OK, {"ok": True}, corr)
        return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"}, corr)


def main() -> None:
    if not SUPABASE_URL or not SUPABASE_ANON_KEY or not SUPABASE_SERVICE_ROLE_KEY:
        raise SystemExit(
            "\nMissing Supabase credentials in .env!\n"
            "Open .env and fill in:\n"
            "  SUPABASE_URL=...\n"
            "  SUPABASE_ANON_KEY=...\n"
            "  SUPABASE_SERVICE_ROLE_KEY=...\n"
            "Then re-run: python supabase_server.py\n"
        )
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()

    start_lock_expiry_sweeper(30)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), SupabaseSeatmateHandler)
    print("\n============================================================")
    print("  Seatmate — Supabase (PostgreSQL) Backend Server")
    print("============================================================")
    print(f"  Supabase URL:     {SUPABASE_URL}")
    print(f"  Passenger Portal: http://localhost:{PORT}  |  http://{ip}:{PORT}")
    print(f"  Admin Console:    http://localhost:{PORT}/admin  |  http://{ip}:{PORT}/admin")
    print("============================================================\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
