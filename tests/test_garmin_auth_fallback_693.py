import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient

import auth
import database
import garmin_client
import main


def _mock_resp(status_code=200, json_data=None, text="", json_exc=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = json_data
    return resp


def _fake_garmin_raw_act(act_id="9901"):
    return {
        "activityId": act_id,
        "activityName": "Rodaje Suave",
        "activityType": {"typeKey": "running"},
        "startTimeLocal": "2026-12-04 08:00:00",
        "duration": 2400.0,
        "distance": 8000.0,
        "averageHR": 144,
        "maxHR": 162,
        "calories": 540,
        "elevationGain": 52,
    }


class TestGarminAuthFallback693(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_693.db"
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
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-693"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass693!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass693!"})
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

    def test_01_token_exchange_401_auth_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(401, text="Unauthorized")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertEqual(res["http_status"], 401)
            self.assertEqual(res["error_type"], "auth_error")
            self.assertEqual(res["attempts"], 1)
            self.assertNotIn("GCDC_SECRET_KEY", json.dumps(res))

    def test_02_token_exchange_403_auth_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(403, text="Forbidden")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertEqual(res["http_status"], 403)
            self.assertEqual(res["error_type"], "auth_error")
            self.assertEqual(res["attempts"], 1)

    def test_03_token_exchange_429_network_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(429, text="Too Many Requests")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertEqual(res["http_status"], 429)
            self.assertEqual(res["error_type"], "network_error")
            self.assertEqual(res["attempts"], 1)

    def test_04_token_exchange_503_network_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(503, text="Service Unavailable")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertEqual(res["http_status"], 503)
            self.assertEqual(res["error_type"], "network_error")
            self.assertEqual(res["attempts"], 1)

    def test_05_token_exchange_timeout_network_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", side_effect=requests.Timeout("timeout")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertIsNone(res["http_status"])
            self.assertEqual(res["error_type"], "network_error")
            self.assertEqual(res["attempts"], 1)

    def test_06_token_exchange_connection_error_network_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", side_effect=requests.ConnectionError("dns fail")):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertIsNone(res["http_status"])
            self.assertEqual(res["error_type"], "network_error")
            self.assertEqual(res["attempts"], 1)

    def test_07_token_exchange_invalid_json_or_empty_token_parse_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(200, text="{not-json", json_exc=ValueError("bad json"))):
            res = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res["token"])
            self.assertEqual(res["http_status"], 200)
            self.assertEqual(res["error_type"], "parse_error")

        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(200, json_data={}, text="{}")):
            res2 = garmin_client._get_personal_api_token_with_diagnostics(force_refresh=True)
            self.assertIsNone(res2["token"])
            self.assertEqual(res2["error_type"], "parse_error")

    def test_08_garth_oauth_read_fallback_succeeds_when_personal_api_fails(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.return_value = [_fake_garmin_raw_act("9901")]
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(401, text="Unauthorized")), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["sync_status"], "ok")
            self.assertEqual(res["channel"], "garth_oauth")
            self.assertEqual(res["http_status"], 200)
            self.assertEqual(len(res["activities"]), 1)
            self.assertIn("9901", str(res["activities"][0]["id"]))
            mock_garth.connectapi.assert_called_once_with(
                "/activitylist-service/activities/search/activities",
                params={"limit": 30, "start": 0},
            )

    def test_09_invalid_garth_oauth_when_no_personal_key_reports_auth_error(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = RuntimeError("401 Unauthorized")
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["channel"], "garth_oauth")
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["activities"], [])

    def test_10_simultaneous_personal_api_and_garth_failure_preserves_personal_diagnostics(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = requests.Timeout("garth timeout")
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(403, text="Forbidden")), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["channel"], "personal_api")
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["http_status"], 403)
            self.assertIn("403", res["error_detail"])
            self.assertIn("Garth OAuth", res["error_detail"])

    def test_11_zero_leakage_of_secrets_in_diagnostics_and_api_response(self):
        secret_key = "GCDC_SUPER_SECRET_API_KEY_12345"
        secret_jwt = "eyJhbGciOiJIUzI1NiJ9.SUPER_SECRET_JWT.SIG"
        with patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(garmin_client, "get_saved_personal_key", return_value=secret_key), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(401, text=f"bad key {secret_key} cookie=SESSIONID123")), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
             patch.object(garmin_client, "get_garmin_athlete_profile", return_value={}), \
             patch.object(main.wellness_engine, "sync_wellness_range", return_value={"days_synced": 0}):
            r = self.client.get("/api/garmin/sync")
            self.assertEqual(r.status_code, 200)
            raw_json = r.text
            self.assertNotIn(secret_key, raw_json)
            self.assertNotIn(secret_jwt, raw_json)
            self.assertNotIn("SESSIONID123", raw_json)
            self.assertNotIn("Bearer ", raw_json)
            self.assertNotIn("ApiKey ", raw_json)

    def test_12_backwards_compatibility_of_existing_helpers(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(200, json_data={"access_token": "jwt_abc"}, text='{"access_token":"jwt_abc"}')):
            tok = garmin_client._get_personal_api_token(force_refresh=True)
            self.assertEqual(tok, "jwt_abc")

        mock_garth = MagicMock()
        mock_garth.connectapi.return_value = [_fake_garmin_raw_act("9902")]
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            acts = garmin_client.get_garmin_history(limit=10, start=0)
            self.assertEqual(len(acts), 1)
            self.assertIn("9902", str(acts[0]["id"]))

            inc = garmin_client.sync_garmin_incremental(known_ids=set(), batch_size=10, max_batches=1)
            self.assertEqual(len(inc), 1)
            self.assertIn("9902", str(inc[0]["id"]))

    def test_13_zero_garmin_writes_via_garth_and_readonly_enforced(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.return_value = [_fake_garmin_raw_act("9903")]
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            garmin_client.get_garmin_history_with_diagnostics(limit=5, start=0)
            self.assertEqual(mock_garth.method_calls[0][0], "connectapi")
            self.assertEqual(len(mock_garth.method_calls), 1)

        self.assertTrue(garmin_client.is_garmin_readonly())
        res_write = garmin_client.send_workout_to_garmin_watch({"workoutName": "Test", "scheduledDate": "2026-12-05"})
        self.assertEqual(res_write.get("status"), "readonly_blocked")

    def test_14_garth_none_response_preserves_personal_api_error(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.return_value = None
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(401, text="Unauthorized")), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["channel"], "personal_api")
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["http_status"], 401)
            self.assertIn("401", res["error_detail"])
            self.assertIn("Garth OAuth devolvió respuesta inválida", res["error_detail"])
            self.assertNotEqual(res["sync_status"], "ok")

    def test_15_garth_invalid_format_preserves_personal_error_or_reports_parse_error(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.return_value = {"unexpected": "dict"}
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_SECRET_KEY"), \
             patch.object(garmin_client.requests, "post", return_value=_mock_resp(503, text="Unavailable")), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["channel"], "personal_api")
            self.assertEqual(res["sync_status"], "network_error")
            self.assertEqual(res["http_status"], 503)
            self.assertIn("Garth OAuth devolvió respuesta inválida", res["error_detail"])

        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res2 = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res2["channel"], "garth_oauth")
            self.assertEqual(res2["sync_status"], "parse_error")

    def test_16_garth_missing_oauth_token_and_expired_session_classify_as_auth_error(self):
        class GarthException(Exception):
            pass

        for exc in (
            RuntimeError("No OAuth1 token available"),
            RuntimeError("Session expired, login required"),
            GarthException("Invalid OAuth2 state"),
        ):
            mock_garth = MagicMock()
            mock_garth.connectapi.side_effect = exc
            with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
                 patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
                res = garmin_client.get_garmin_history_with_diagnostics(limit=10, start=0)
                self.assertEqual(res["channel"], "garth_oauth")
                self.assertEqual(res["sync_status"], "auth_error")

        # Contextual check: bare word 'token' in a network/rate-limit message must NOT be misclassified as auth_error
        mock_garth_net = MagicMock()
        mock_garth_net.connectapi.side_effect = requests.Timeout("timeout waiting for token bucket")
        with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth_net):
            res_net = garmin_client.get_garmin_history_with_diagnostics(limit=10, start=0)
            self.assertEqual(res_net["sync_status"], "network_error")

    def test_17_garth_readonly_fallback_never_calls_login_or_saves_tokens(self):
        with tempfile.TemporaryDirectory() as empty_token_dir, \
             patch.object(garmin_client, "TOKEN_DIR", Path(empty_token_dir)), \
             patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client, "_save_garth_dumps_to_db") as mock_save_db, \
             patch.object(garmin_client.garth.Client, "login", side_effect=AssertionError("Must never call login()")), \
             patch.object(garmin_client.garth.Client, "dump", side_effect=AssertionError("Must never call dump()")), \
             patch.dict(os.environ, {"GARMIN_EMAIL": "aaron@example.com", "GARMIN_PASSWORD": "secret"}):
            res = garmin_client.get_garmin_history_with_diagnostics(limit=10, start=0)
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertIn("No hay sesión", res["error_detail"])
            mock_save_db.assert_not_called()
            self.assertIsNone(database.get_setting("garmin_oauth_tokens_json"))
            self.assertEqual(list(Path(empty_token_dir).glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
