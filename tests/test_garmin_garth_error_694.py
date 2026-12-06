import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient
from garth.exc import GarthHTTPError

import auth
import database
import garmin_client
import main


def _make_http_resp(status_code, reason="Error", url="https://connectapi.garmin.com/activitylist-service/activities/search/activities", text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.reason = reason
    resp.url = url
    resp.text = text
    return resp


class TestGarminGarthError694(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_694.db"
        database._DB_INITIALIZED = False
        database.init_db()
        garmin_client._invalidate_personal_api_token()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-694"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass694!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass694!"})
        self.assertEqual(login_res.status_code, 200)

    def tearDown(self):
        garmin_client._invalidate_personal_api_token()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp_dir.cleanup()

    def test_01_requests_http_error_401(self):
        resp = _make_http_resp(401, reason="Unauthorized", url="https://connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0")
        err = requests.HTTPError("401 Unauthorized", response=resp)
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = err
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["channel"], "garth_oauth")
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["http_status"], 401)
            self.assertEqual(res["garth_http_status"], 401)
            self.assertEqual(res["garth_error_type"], "auth_error")
            self.assertEqual(res["garth_error_reason"], "Unauthorized")
            self.assertEqual(res["garth_error_url"], "https://connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0")

    def test_02_requests_http_error_403(self):
        resp = _make_http_resp(403, reason="Forbidden")
        err = requests.HTTPError("403 Forbidden", response=resp)
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = err
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["garth_http_status"], 403)
            self.assertEqual(res["garth_error_type"], "auth_error")
            self.assertEqual(res["garth_error_reason"], "Forbidden")

    def test_03_requests_http_error_429(self):
        resp = _make_http_resp(429, reason="Too Many Requests")
        err = requests.HTTPError("429 Too Many Requests", response=resp)
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = err
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "network_error")
            self.assertEqual(res["garth_http_status"], 429)
            self.assertEqual(res["garth_error_type"], "network_error")
            self.assertEqual(res["garth_error_reason"], "Too Many Requests")

    def test_04_garth_http_error_401(self):
        resp = _make_http_resp(401, reason="Unauthorized", url="https://connectapi.garmin.com/activitylist-service/activities/search/activities")
        inner = requests.HTTPError("401 Client Error", response=resp)
        err = GarthHTTPError(msg="Error in request", error=inner)
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = err
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["garth_http_status"], 401)
            self.assertEqual(res["garth_error_type"], "auth_error")
            self.assertEqual(res["garth_error_reason"], "Unauthorized")
            self.assertIn("GarthHTTPError: HTTP 401", res["error_detail"])

    def test_05_error_without_response(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = requests.ConnectionError("dns failure")
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "network_error")
            self.assertIsNone(res["garth_http_status"])
            self.assertEqual(res["garth_error_type"], "network_error")
            self.assertIsNone(res["garth_error_reason"])
            self.assertIsNone(res["garth_error_url"])

    def test_06_url_query_string_and_userinfo_stripped(self):
        resp = _make_http_resp(
            403,
            reason="Forbidden",
            url="https://user:secret@connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0?oauth_token=SECRET_TOK&limit=30#frag",
        )
        err = requests.HTTPError("403", response=resp)
        info = garmin_client._extract_garth_http_info(err)
        self.assertEqual(info["url"], "https://connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0")
        self.assertNotIn("SECRET_TOK", str(info["url"]))
        self.assertNotIn("user:secret", str(info["url"]))
        self.assertNotIn("?", str(info["url"]))

    def test_07_sensitive_response_body_and_exception_text_never_logged_or_returned(self):
        secret_body = "BODY_SECRET_JWT_eyJ_COOKIE_SESSION999_Bearer_ABC"
        resp = _make_http_resp(
            401,
            reason="Unauthorized",
            url="https://connectapi.garmin.com/activitylist-service/activities/search/activities?token=QUERY_SECRET",
            text=secret_body,
        )
        err = requests.HTTPError(f"401 {secret_body} Authorization: Bearer SECRET_AUTH", response=resp)
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = err
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
             patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
        logs = buf.getvalue()
        serialized = json.dumps(res)
        for secret in (secret_body, "QUERY_SECRET", "SECRET_AUTH", "Authorization:"):
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret, serialized)
        self.assertIn("status=401", logs)

    def test_08_personal_api_500_and_garth_401_preserved_separately(self):
        p_resp = _make_http_resp(500, reason="Internal Server Error", text="Personal API error")
        g_resp = _make_http_resp(401, reason="Unauthorized", url="https://connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0")
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = requests.HTTPError("401", response=g_resp)
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=p_resp), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["channel"], "personal_api")
            self.assertEqual(res["sync_status"], "network_error")
            self.assertEqual(res["http_status"], 500)
            self.assertEqual(res["garth_http_status"], 401)
            self.assertEqual(res["garth_error_type"], "auth_error")
            self.assertEqual(res["garth_error_reason"], "Unauthorized")
            self.assertIn("HTTP 500", res["error_detail"])
            self.assertIn("HTTP 401", res["error_detail"])

    def test_09_zero_leakage_in_api_sync_diagnostics_and_logs(self):
        secret_key = "GCDC_KEY_XYZ_987"
        secret_oauth = "OAUTH_TOKEN_SECRET_654"
        p_resp = _make_http_resp(500, reason="Internal Server Error", text=f"ApiKey {secret_key}")
        g_resp = _make_http_resp(
            403,
            reason="Forbidden",
            url=f"https://connectapi.garmin.com/activitylist-service/activities/search/activities?oauth_token={secret_oauth}",
            text=f"cookie=GARMIN_SESSION_{secret_oauth}",
        )
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = requests.HTTPError(f"403 {secret_oauth}", response=g_resp)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
             patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(garmin_client, "get_saved_personal_key", return_value=secret_key), \
             patch.object(garmin_client.requests, "post", return_value=p_resp), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth), \
             patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
             patch.object(garmin_client, "get_garmin_athlete_profile", return_value={}), \
             patch.object(main.wellness_engine, "sync_wellness_range", return_value={"days_synced": 0}):
            r = self.client.get("/api/garmin/sync")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["diagnostics"]["http_status"], 500)
        self.assertEqual(body["diagnostics"]["garth_http_status"], 403)
        self.assertEqual(body["diagnostics"]["garth_error_type"], "auth_error")
        logs = buf.getvalue()
        for secret in (secret_key, secret_oauth, "GARMIN_SESSION", "ApiKey "):
            self.assertNotIn(secret, r.text)
            self.assertNotIn(secret, logs)


if __name__ == "__main__":
    unittest.main()
