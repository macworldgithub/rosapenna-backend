"""N12 staff sign-in, roles, lockout, and report access."""

import datetime as dt
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import asyncio
import json
import types

from tests.test_pre_arrival_api import async_asgi_request
from mongomock import MongoClient

from rosapenna_backend.api.routes import staff_auth, staff_reports
from rosapenna_backend.api import staff_security
from rosapenna_backend.services import staff_accounts
from rosapenna_backend.services.staff_accounts import StaffAccountError, StaffAccountService, StaffAuthError

PW = "Correct-Horse-9-Battery"


class _Settings:
    environment = "production"
    security_bypass_in_dev = False
    api_key = "k" * 40
    staff_api_key = "s" * 40
    rate_limit_per_minute = 1000
    trusted_proxy_cidrs = ""


class StaffAccountServiceTests(unittest.TestCase):
    def setUp(self):
        self.svc = StaffAccountService(MongoClient(tz_aware=True)["t"])
        self.svc.create_user("Admin@Example.com", PW, "admin", created_by="console")

    def test_password_is_hashed_not_stored(self):
        doc = self.svc.users.find_one({"email": "admin@example.com"})
        self.assertTrue(doc["password_hash"].startswith("scrypt$"))
        self.assertNotIn(PW, doc["password_hash"])

    def test_login_and_session_token_hashed(self):
        token, session = self.svc.login("admin@example.com", PW)
        self.assertEqual(session.role, "admin")
        self.assertIsNone(self.svc.sessions.find_one({"token_hash": token}))
        self.assertEqual(self.svc.validate(token).email, "admin@example.com")
        self.svc.logout(token)
        self.assertIsNone(self.svc.validate(token))

    def test_same_error_for_unknown_and_wrong_password(self):
        with self.assertRaises(StaffAuthError) as a:
            self.svc.login("nobody@example.com", PW)
        with self.assertRaises(StaffAuthError) as b:
            self.svc.login("admin@example.com", "wrong-password-xx")
        self.assertEqual(str(a.exception), str(b.exception))

    def test_lockout_after_five_failures(self):
        for _ in range(5):
            with self.assertRaises(StaffAuthError):
                self.svc.login("admin@example.com", "wrong-password-xx")
        with self.assertRaises(StaffAuthError):
            self.svc.login("admin@example.com", PW)  # correct password still refused while locked

    def test_idle_session_expires(self):
        token, _ = self.svc.login("admin@example.com", PW)
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        self.svc.sessions.update_one({}, {"$set": {"last_seen_at": old}})
        self.assertIsNone(self.svc.validate(token))

    def test_weak_password_and_duplicate_rejected(self):
        with self.assertRaises(StaffAccountError):
            self.svc.create_user("a@example.com", "short", "staff", created_by="x")
        with self.assertRaises(StaffAccountError):
            self.svc.create_user("a@example.com", "aaaaaaaaaaaaaaaa", "staff", created_by="x")
        with self.assertRaises(StaffAccountError):
            self.svc.create_user("admin@example.com", PW, "staff", created_by="x")

    def test_disable_kills_sessions_and_last_admin_kept(self):
        self.svc.create_user("staff@example.com", PW, "staff", created_by="admin@example.com")
        token, _ = self.svc.login("staff@example.com", PW)
        self.svc.set_active("staff@example.com", False, actor="admin@example.com")
        self.assertIsNone(self.svc.validate(token))
        with self.assertRaises(StaffAccountError):
            self.svc.set_active("admin@example.com", False, actor="other@example.com")


class _Client:
    def __init__(self, app):
        self.app = app

    def _do(self, method, path, json_body=None, headers=None):
        body = json.dumps(json_body).encode() if json_body is not None else b""
        h = dict(headers or {})
        if json_body is not None:
            h["content-type"] = "application/json"
        status, _, raw = asyncio.run(async_asgi_request(self.app, method, path, headers=h, body=body))
        text = raw.decode("utf-8", "replace")
        return types.SimpleNamespace(status_code=status, text=text, json=lambda: json.loads(text))

    def get(self, path, headers=None):
        return self._do("GET", path, headers=headers)

    def post(self, path, json=None, headers=None):
        return self._do("POST", path, json_body=json, headers=headers)


class StaffRoutesTests(unittest.TestCase):
    def setUp(self):
        self.db = MongoClient(tz_aware=True)["routes"]
        app = FastAPI()
        app.state.mongo_database = self.db
        app.include_router(staff_auth.router)
        app.include_router(staff_reports.router)
        self.patches = [
            patch("rosapenna_backend.api.security.settings", _Settings),
            patch.object(staff_security, "settings", _Settings),
        ]
        for p in self.patches:
            p.start()
        staff_auth._login_attempts.clear()
        self.client = _Client(app)
        self.key = {"X-API-Key": _Settings.api_key}
        StaffAccountService(self.db).create_user("admin@example.com", PW, "admin", created_by="console")

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _login(self, email="admin@example.com", pw=PW):
        r = self.client.post("/staff/auth/login", json={"email": email, "password": pw}, headers=self.key)
        return r

    def test_requires_api_key(self):
        r = self.client.post("/staff/auth/login", json={"email": "admin@example.com", "password": PW})
        self.assertEqual(r.status_code, 401)

    def test_admin_creates_staff_and_staff_cannot_manage(self):
        token = self._login().json()["token"]
        h = {**self.key, "X-Staff-Session": token}
        r = self.client.post("/staff/auth/users", json={"email": "s@example.com", "password": PW, "role": "staff"}, headers=h)
        self.assertEqual(r.status_code, 201)
        staff_token = self._login("s@example.com").json()["token"]
        sh = {**self.key, "X-Staff-Session": staff_token}
        self.assertEqual(self.client.get("/staff/auth/users", headers=sh).status_code, 403)
        self.assertEqual(self.client.get("/staff/auth/me", headers=sh).json()["role"], "staff")

    def test_machine_key_cannot_manage_staff(self):
        h = {**self.key, "X-Staff-Token": _Settings.staff_api_key}
        self.assertEqual(self.client.get("/staff/auth/users", headers=h).status_code, 401)

    def test_report_requires_session_and_hides_personal_data(self):
        self.assertEqual(self.client.get("/staff/reports/pre-arrival", headers=self.key).status_code, 401)
        arrival = (dt.date.today() + dt.timedelta(days=20)).isoformat()
        self.db["mmb_booking_linkages"].insert_one({
            "booking_reference": "RSP-TEST-1", "opera_stay": {"arrival_date": arrival, "hotel_id": "ROSA"},
            "lead_guest": {"email": "guest@example.com", "last_name": "Secret"},
            "created_at": dt.datetime.now(dt.timezone.utc),
            "brs_rounds": [{"date": arrival, "caddy_request_status": "failed"}],
        })
        token = self._login().json()["token"]
        r = self.client.get("/staff/reports/pre-arrival", headers={**self.key, "X-Staff-Session": token})
        self.assertEqual(r.status_code, 200)
        body = r.text
        self.assertNotIn("guest@example.com", body)
        self.assertNotIn("Secret", body)
        kinds = {(c["kind"], c["status"]) for c in r.json()["cases"]}
        self.assertIn(("rooming", "missing"), kinds)
        self.assertIn(("caddy", "failed"), kinds)
        self.assertIn(("late_booking", "late_booking"), kinds)

    def test_login_throttle(self):
        for _ in range(staff_auth._LOGIN_MAX_PER_CLIENT):
            self._login(pw="wrong-password-xx")
        self.assertEqual(self._login().status_code, 429)


if __name__ == "__main__":
    unittest.main()
