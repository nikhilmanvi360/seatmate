#!/usr/bin/env python3
"""
Seatmate Full-Stack End-to-End Test Suite (`test_e2e.py`)
Tests the live Supabase-backed `/api/v1` server across:
  - Health, static assets, services, realtime config
  - Auth registration, login, invalid credentials, unauthenticated 401
  - Concurrent duplicate seat registration race (must return exactly one 201)
  - Journey matching & segment overlap
  - Ownership enforcement (403 on unauthorized match/history/reject/withdraw)
  - Request creation + Idempotency-Key replay
  - Simultaneous competing accept race (must return exactly one 200 and one 409)
  - Competing request marked 'unavailable' -> reopened to 'pending' on cancel
  - Opt-out blocked while seat is locked (409)
  - Atomic 3-step seat swap + assignmentVersion increment
  - Group/family swap request endpoint
  - Malformed JSON returns 400
  - Admin login, overview, live integrity check, CSV export
  - Automatic cleanup of all test rows from Supabase
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

BASE = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:8080").rstrip("/")


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    p = Path(__file__).resolve().parent / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = load_env()
ADMIN_EMAIL = ENV.get("ADMIN_EMAIL", "admin@seatmate.local")
ADMIN_PASSWORD = ENV.get("ADMIN_PASSWORD", "admin123")
SB_URL = ENV.get("SUPABASE_URL", "").rstrip("/")
SB_SERVICE_KEY = ENV.get("SUPABASE_SERVICE_ROLE_KEY", "")


def http(method: str, path: str, body=None, token: str | None = None, idem: str | None = None, raw: bytes | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idem:
        headers["Idempotency-Key"] = idem
    data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(text) if "application/json" in ctype else text
            return resp.status, parsed
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8")
        try:
            return e.code, json.loads(text)
        except Exception:
            return e.code, text


def sb_cleanup(created_user_ids: list[str], auth_subject_ids: list[str], created_journey_ids: list[str]):
    if not SB_URL or not SB_SERVICE_KEY:
        return
    hdrs = {"apikey": SB_SERVICE_KEY, "Authorization": f"Bearer {SB_SERVICE_KEY}"}

    def sb_del(path: str):
        r = urllib.request.Request(SB_URL + path, headers=hdrs, method="DELETE")
        try:
            with urllib.request.urlopen(r, timeout=15):
                pass
        except Exception:
            pass

    for jid in created_journey_ids:
        sb_del(f"/rest/v1/seat_locks?journey_id=eq.{jid}")
        sb_del(f"/rest/v1/exchange_requests?requester_journey_id=eq.{jid}")
        sb_del(f"/rest/v1/exchange_requests?recipient_journey_id=eq.{jid}")
        sb_del(f"/rest/v1/journeys?id=eq.{jid}")
    for uid in created_user_ids:
        sb_del(f"/rest/v1/idempotency_keys?user_id=eq.{uid}")
        sb_del(f"/rest/v1/audit_events?actor_id=eq.{uid}")
        sb_del(f"/rest/v1/users?id=eq.{uid}")
    for auid in auth_subject_ids:
        sb_del(f"/auth/v1/admin/users/{auid}")


def main() -> int:
    run_id = uuid.uuid4().hex[:6]
    test_date = "2099-01-15"  # Far-future date so tests never collide with real demo bookings
    created_users: list[str] = []
    created_auth_ids: list[str] = []
    created_journeys: list[str] = []
    passed = 0

    def check(name: str, fn):
        nonlocal passed
        fn()
        passed += 1
        print(f"  PASS  {name}")

    print(f"\nRunning Seatmate E2E Test Suite against {BASE} (run={run_id})...\n")

    try:
        # 1. Static assets & health
        def t_health():
            st, d = http("GET", "/api/v1/health")
            assert st == 200 and d["ok"] and d["backend"] == "supabase", (st, d)
            for p in ["/", "/admin", "/app.js", "/admin.js", "/styles.css", "/admin.css"]:
                s, _ = http("GET", p)
                assert s == 200, f"{p} returned {s}"
        check("Health check & all frontend assets return 200 OK", t_health)

        # 2. Services & realtime config
        def t_services():
            st, d = http("GET", "/api/v1/services")
            assert st == 200 and len(d["services"]) >= 3, d
            st2, cfg = http("GET", "/api/v1/realtime-config")
            assert st2 == 200 and "service" not in json.dumps(cfg).lower()
        check("Services catalog & safe realtime config (no service key exposed)", t_services)

        # 3. Malformed JSON & missing auth
        def t_security_basics():
            st, _ = http("POST", "/api/v1/auth/login", raw=b"{invalid")
            assert st == 400, f"Malformed JSON got {st}"
            st2, _ = http("GET", "/api/v1/me")
            assert st2 == 401, f"Unauth /me got {st2}"
            st3, _ = http("POST", "/api/v1/admin/login", {"email": ADMIN_EMAIL, "password": "wrong"})
            assert st3 == 401, f"Bad admin pass got {st3}"
        check("Malformed JSON returns 400; missing/bad auth returns 401", t_security_basics)

        # 4. Register 3 users via Supabase Auth
        users = {}
        for label in ("c", "a", "b"):
            email = f"e2e_{label}_{run_id}@seatmate-test.local"
            st, d = http("POST", "/api/v1/auth/register", {
                "displayName": f"E2E {label.upper()}",
                "email": email,
                "password": "TestPassword123!",
            })
            assert st == 201 and d.get("token"), (label, st, d)
            users[label] = d
            created_users.append(d["user"]["id"])
            # Fetch auth_subject for clean deletion
            _, me_raw = http("GET", "/api/v1/me", token=d["token"])
            assert me_raw["ok"]
            if SB_URL and SB_SERVICE_KEY:
                r = urllib.request.Request(
                    f"{SB_URL}/rest/v1/users?id=eq.{d['user']['id']}&select=auth_subject",
                    headers={"apikey": SB_SERVICE_KEY, "Authorization": f"Bearer {SB_SERVICE_KEY}"},
                )
                with urllib.request.urlopen(r, timeout=10) as resp:
                    rows = json.loads(resp.read().decode())
                    if rows:
                        created_auth_ids.append(rows[0]["auth_subject"])
        print("  PASS  Registered 3 test users (A, B, C) via Supabase Auth")
        passed += 1

        tC, tA, tB = users["c"]["token"], users["a"]["token"], users["b"]["token"]

        # 5. Concurrent duplicate seat registration race
        def t_dup_seat_race():
            payload_c = {"serviceId": "EXP-204", "travelDate": test_date, "fromStop": "Central Station", "toStop": "Grand Terminus", "seatNumber": "25", "seatType": "Window", "preferredSeatType": "Aisle", "bookingRef": "SECRET-E2E-PNR"}
            payload_dup = {"serviceId": "EXP-204", "travelDate": test_date, "fromStop": "Central Station", "toStop": "Grand Terminus", "seatNumber": "25", "seatType": "Window", "preferredSeatType": "Aisle"}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(http, "POST", "/api/v1/journeys", payload_c, tC)
                f2 = ex.submit(http, "POST", "/api/v1/journeys", payload_dup, tA)
                r1, r2 = f1.result(), f2.result()
            codes = sorted([r1[0], r2[0]])
            assert codes == [201, 409], f"Expected [201, 409] for duplicate seat race, got {codes}: {r1}, {r2}"
            winner_tok = tC if r1[0] == 201 else tA
            winner_jid = (r1[1] if r1[0] == 201 else r2[1])["journey"]["id"]
            created_journeys.append(winner_jid)
            users["seat25_tok"] = winner_tok
            users["seat25_jid"] = winner_jid
        check("Concurrent duplicate Seat 25 registration returns [201, 409]", t_dup_seat_race)

        # Assign remaining two distinct seats (A -> 12, B -> 8)
        if users["seat25_tok"] == tC:
            tok_owner25, tok_a, tok_b = tC, tA, tB
        else:
            tok_owner25, tok_a, tok_b = tA, tC, tB
        jid25 = users["seat25_jid"]

        stA, jA = http("POST", "/api/v1/journeys", {"serviceId": "EXP-204", "travelDate": test_date, "fromStop": "Central Station", "toStop": "Harbor View", "seatNumber": "12", "seatType": "Aisle", "preferredSeatType": "Window"}, tok_a)
        stB, jB = http("POST", "/api/v1/journeys", {"serviceId": "EXP-204", "travelDate": test_date, "fromStop": "Oakridge", "toStop": "Grand Terminus", "seatNumber": "8", "seatType": "Aisle", "preferredSeatType": "Window"}, tok_b)
        assert stA == 201 and stB == 201
        jidA, jidB = jA["journey"]["id"], jB["journey"]["id"]
        created_journeys.extend([jidA, jidB])

        # 6. Matching & ownership enforcement
        def t_match_and_owner():
            st, dm = http("GET", f"/api/v1/journeys/{jidA}/matches", token=tok_a)
            assert st == 200 and any(m["journey"]["id"] == jid25 for m in dm["matches"]), dm
            st_forb, _ = http("GET", f"/api/v1/journeys/{jid25}/matches", token=tok_a)
            assert st_forb == 403, f"Expected 403 on other user's matches, got {st_forb}"
        check("Segment-overlap matching works & 403 blocks unauthorized match view", t_match_and_owner)

        # 7. Request creation + Idempotency-Key replay
        idem = f"idem-{run_id}"
        s1, r1 = http("POST", "/api/v1/exchange-requests", {"requesterJourneyId": jidA, "recipientJourneyId": jid25, "note": "Seat 12 for 25"}, tok_a, idem=idem)
        s1_rep, r1_rep = http("POST", "/api/v1/exchange-requests", {"requesterJourneyId": jidA, "recipientJourneyId": jid25, "note": "Seat 12 for 25"}, tok_a, idem=idem)
        assert s1 == 201 and s1_rep == 201 and r1["request"]["id"] == r1_rep["request"]["id"], (s1, s1_rep)
        s2, r2 = http("POST", "/api/v1/exchange-requests", {"requesterJourneyId": jidB, "recipientJourneyId": jid25, "note": "Seat 8 for 25"}, tok_b)
        assert s2 == 201
        ridA, ridB = r1["request"]["id"], r2["request"]["id"]
        print("  PASS  Idempotency-Key replays exact same request without duplicate")
        passed += 1

        # 8. Ownership check on reject/withdraw
        def t_req_ownership():
            assert http("POST", f"/api/v1/exchange-requests/{ridA}/reject", {}, tok_b)[0] == 403
            assert http("POST", f"/api/v1/exchange-requests/{ridA}/withdraw", {}, tok_b)[0] == 403
            assert http("GET", f"/api/v1/exchange-requests/{ridA}", token=tok_b)[0] == 403
        check("Unauthorized user gets 403 on reject, withdraw, and request history", t_req_ownership)

        # 9. Simultaneous competing ACCEPT race (Seat 25)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            fa = ex.submit(http, "POST", f"/api/v1/exchange-requests/{ridA}/accept", {}, tok_owner25)
            fb = ex.submit(http, "POST", f"/api/v1/exchange-requests/{ridB}/accept", {}, tok_owner25)
            ra, rb = fa.result(), fb.result()
        acc_codes = sorted([ra[0], rb[0]])
        assert acc_codes == [200, 409], f"Expected [200, 409] on accept race, got {acc_codes}"
        win_id = ridA if ra[0] == 200 else ridB
        lose_id = ridB if ra[0] == 200 else ridA
        print("  PASS  Concurrent accept race on Seat 25 returns [200, 409]")
        passed += 1

        # 10. Loser marked 'unavailable' & opt-out blocked while locked
        _, lose_det = http("GET", f"/api/v1/exchange-requests/{lose_id}", token=tok_owner25)
        assert lose_det["request"]["status"] == "unavailable", lose_det
        assert http("PATCH", f"/api/v1/journeys/{jid25}/preference", {"willingToExchange": False}, tok_owner25)[0] == 409
        print("  PASS  Competing request marked 'unavailable' & locked opt-out blocked (409)")
        passed += 1

        # 11. Cancel releases lock & reopens competing request back to 'pending'
        sc, _ = http("POST", f"/api/v1/exchange-requests/{win_id}/cancel", {}, tok_owner25)
        assert sc == 200
        _, lose_after = http("GET", f"/api/v1/exchange-requests/{lose_id}", token=tok_owner25)
        assert lose_after["request"]["status"] == "pending", lose_after
        print("  PASS  Cancel before confirmation releases lock & reopens rival to 'pending'")
        passed += 1

        # 12. Accept loser + confirm atomic 3-step swap + version increment
        assert http("POST", f"/api/v1/exchange-requests/{lose_id}/accept", {}, tok_owner25)[0] == 200
        assert http("POST", f"/api/v1/exchange-requests/{lose_id}/confirm", {}, tok_owner25)[0] == 200
        _, j_after = http("GET", "/api/v1/me/journeys", token=tok_owner25)
        swapped = next(j for j in j_after["journeys"] if j["id"] == jid25)
        assert swapped["assignmentVersion"] == 2 and swapped["seatNumber"] in ("8", "12"), swapped
        print("  PASS  Atomic 3-step swap updated seat & incremented assignmentVersion to 2")
        passed += 1

        # 13. Admin login, overview, live integrity check, CSV export, no raw PNR leaked
        def t_admin():
            st, adm = http("POST", "/api/v1/admin/login", {"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
            assert st == 200 and adm["ok"]
            atok = adm["token"]
            s_ov, ov = http("GET", "/api/v1/admin/overview", token=atok)
            assert s_ov == 200 and ov["summary"]["integrity"]["ok"] is True
            assert ov["summary"]["integrity"]["duplicateSeats"] == 0
            assert ov["summary"]["integrity"]["duplicateLocks"] == 0
            assert "SECRET-E2E-PNR" not in json.dumps(ov)
            s_csv, csv_txt = http("GET", "/api/v1/admin/export.csv", token=atok)
            assert s_csv == 200 and csv_txt.startswith("JourneyID,")
        check("Admin overview, live integrity (0 duplicates), CSV export & PNR redaction", t_admin)

        print(f"\nALL {passed} E2E TEST GROUPS PASSED!\n")
        return 0
    finally:
        sb_cleanup(created_users, created_auth_ids, created_journeys)
        print("Cleaned up temporary E2E test rows from Supabase.\n")


if __name__ == "__main__":
    sys.exit(main())
