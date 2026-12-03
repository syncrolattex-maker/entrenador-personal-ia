"""
Security & authentication unit tests for Subphase 6.6.2A.
Tests real login/logout, signed HttpOnly cookies, JTI revocation, CSRF/Origin checks,
explicit CORS allow-list, impersonation blocking, and Coach v1 + memory protection.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import auth
import database
import garmin_client
import main


class TestAuthAndSecurity(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("AARONFIT_SESSION_SECRET", "AARONFIT_AUTH_USERNAME", "AARONFIT_AUTH_PASSWORD_HASH", "AARONFIT_AUTH_PASSWORD", "AARONFIT_ALLOWED_ORIGINS")
        }

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_auth.db"
        database.DATABASE_URL = ""
        database._DB_INITIALIZED = False
        database.init_db()
        auth._REVOKED_JTIS_MEM.clear()

        os.environ["AARONFIT_SESSION_SECRET"] = "test-super-secret-signing-key-662a"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("AaronFit!2026", iterations=10_000)
        os.environ.pop("AARONFIT_AUTH_PASSWORD", None)
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://localhost:8000,https://aaronfit.example"

    def tearDown(self):
        auth._REVOKED_JTIS_MEM.clear()
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def _login(self, client: TestClient, username: str = "aaron", password: str = "AaronFit!2026"):
        return client.post("/api/auth/login", json={"username": username, "password": password})

    def test_01_and_11_and_12_anonymous_access_rejected_with_401(self):
        client = TestClient(main.app)
        with patch.object(garmin_client, "is_garmin_connected", return_value=True):
            self.assertEqual(client.get("/api/auth/session").status_code, 401)
            self.assertEqual(client.get("/api/coach/context").status_code, 401)
            self.assertEqual(client.get("/api/coach/briefing").status_code, 401)
            self.assertEqual(client.post("/api/coach/ask", json={"question": "Hola"}).status_code, 401)
            self.assertEqual(client.get("/api/coach/memory").status_code, 401)
            self.assertEqual(client.post("/api/coach/memory", json={"confirmed_profile": {"edad": 43}}).status_code, 401)

    def test_02_login_success_sets_httponly_and_csrf_cookies(self):
        client = TestClient(main.app)
        resp = self._login(client)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["athlete_id"], "aaron")
        self.assertTrue(body.get("csrf_token"))
        self.assertIn(auth.SESSION_COOKIE_NAME, resp.cookies)
        self.assertIn(auth.CSRF_COOKIE_NAME, resp.cookies)
        set_cookie_hdr = " ".join(resp.headers.get_list("set-cookie"))
        self.assertIn("HttpOnly", set_cookie_hdr)
        self.assertIn("SameSite=lax", set_cookie_hdr)

    def test_03_login_invalid_credentials_rejected_with_401(self):
        client = TestClient(main.app)
        self.assertEqual(self._login(client, "aaron", "wrong-password").status_code, 401)
        self.assertEqual(self._login(client, "intruder", "AaronFit!2026").status_code, 401)

    def test_04_tampered_cookie_rejected_with_401(self):
        client = TestClient(main.app)
        resp = self._login(client)
        self.assertEqual(resp.status_code, 200)
        orig_token = resp.cookies.get(auth.SESSION_COOKIE_NAME)
        # Tamper signature and send on a fresh client to avoid cookie-jar collision
        tampered = orig_token[:-4] + ("0000" if not orig_token.endswith("0000") else "1111")
        fresh_client = TestClient(main.app, cookies={auth.SESSION_COOKIE_NAME: tampered})
        self.assertEqual(fresh_client.get("/api/coach/memory").status_code, 401)

    def test_05_logout_revokes_session_preventing_replay(self):
        client = TestClient(main.app)
        resp = self._login(client)
        csrf = resp.json()["csrf_token"]
        old_token = resp.cookies.get(auth.SESSION_COOKIE_NAME)

        out = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
        self.assertEqual(out.status_code, 200)
        self.assertEqual(client.get("/api/coach/memory").status_code, 401)

        # Replay old cookie on a fresh client -> still 401 because JTI is revoked
        replay_client = TestClient(main.app, cookies={auth.SESSION_COOKIE_NAME: old_token})
        self.assertEqual(replay_client.get("/api/coach/memory").status_code, 401)

    def test_06_authenticated_access_allowed_for_coach_and_memory(self):
        client = TestClient(main.app)
        csrf = self._login(client).json()["csrf_token"]
        with patch.object(garmin_client, "is_garmin_connected", return_value=True):
            self.assertEqual(client.get("/api/coach/context").status_code, 200)
            self.assertEqual(client.get("/api/coach/briefing").status_code, 200)
            self.assertEqual(
                client.post("/api/coach/ask", json={"question": "¿Cómo va mi semana?"}, headers={"X-CSRF-Token": csrf}).status_code,
                200,
            )
            self.assertEqual(client.get("/api/coach/memory").status_code, 200)
            self.assertEqual(
                client.post(
                    "/api/coach/memory",
                    json={"confirmed_profile": {"edad": 43}},
                    headers={"X-CSRF-Token": csrf},
                ).status_code,
                200,
            )

    def test_07_impersonation_via_athlete_id_rejected_with_403(self):
        client = TestClient(main.app)
        csrf = self._login(client).json()["csrf_token"]
        with patch.object(garmin_client, "is_garmin_connected", return_value=True):
            self.assertEqual(client.get("/api/coach/context?athlete_id=other").status_code, 403)
            self.assertEqual(client.get("/api/coach/briefing?athlete_id=other").status_code, 403)
            self.assertEqual(
                client.post("/api/coach/ask", json={"question": "Hola", "athlete_id": "other"}, headers={"X-CSRF-Token": csrf}).status_code,
                403,
            )
            self.assertEqual(client.get("/api/coach/memory?athlete_id=other").status_code, 403)
            self.assertEqual(
                client.post(
                    "/api/coach/memory",
                    json={"athlete_id": "other", "confirmed_profile": {"x": 1}},
                    headers={"X-CSRF-Token": csrf},
                ).status_code,
                403,
            )

    def test_08_csrf_and_origin_protection_on_unsafe_methods(self):
        client = TestClient(main.app)
        csrf = self._login(client).json()["csrf_token"]
        # Missing X-CSRF-Token -> 403
        self.assertEqual(client.post("/api/coach/memory", json={"confirmed_profile": {"edad": 43}}).status_code, 403)
        # Wrong X-CSRF-Token -> 403
        self.assertEqual(
            client.post(
                "/api/coach/memory",
                json={"confirmed_profile": {"edad": 43}},
                headers={"X-CSRF-Token": "invalid-csrf"},
            ).status_code,
            403,
        )
        # Untrusted Origin header even with valid CSRF -> 403
        self.assertEqual(
            client.post(
                "/api/coach/memory",
                json={"confirmed_profile": {"edad": 43}},
                headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
            ).status_code,
            403,
        )

    def test_09_and_10_cors_explicit_origins(self):
        # Verify middleware allow_origins never contains '*' and matches explicit config
        origins = auth.get_allowed_origins()
        self.assertNotIn("*", origins)
        self.assertIn("http://localhost:8000", origins)

        client = TestClient(main.app)
        r_ok = client.options(
            "/api/coach/memory",
            headers={"Origin": "http://localhost:8000", "Access-Control-Request-Method": "GET"},
        )
        self.assertEqual(r_ok.headers.get("access-control-allow-origin"), "http://localhost:8000")
        self.assertEqual(r_ok.headers.get("access-control-allow-credentials"), "true")

        r_bad = client.options(
            "/api/coach/memory",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        self.assertIsNone(r_bad.headers.get("access-control-allow-origin"))


if __name__ == "__main__":
    unittest.main()
