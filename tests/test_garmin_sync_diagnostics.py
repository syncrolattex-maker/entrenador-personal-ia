"""
Tests for Phase 6.9.2 — Garmin Sync Diagnostics, 401 JWT Refresh, Error Distinction,
Read-Only Invariant, and Calendar/Plan Protection.
Covers all 12 required scenarios using mocked HTTP/Garmin calls and temporary SQLite DB.
"""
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


def _fake_garmin_raw_act(act_id="9001", date_str="2026-12-05 08:00:00"):
    return {
        "activityId": act_id,
        "activityName": "Rodaje Diagnóstico",
        "activityType": {"typeKey": "running"},
        "startTimeLocal": date_str,
        "duration": 2400,
        "distance": 8000,
        "averageHR": 146,
        "maxHR": 164,
        "elevationGain": 45,
        "calories": 520,
        "averageSpeed": 3.33,
    }


def _mock_resp(status_code=200, json_data=None, json_exc=None):
    r = MagicMock()
    r.status_code = status_code
    if json_exc is not None:
        r.json.side_effect = json_exc
    else:
        r.json.return_value = json_data
    return r


class TestGarminSyncDiagnostics692(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "AARONFIT_SESSION_SECRET",
                "AARONFIT_AUTH_USERNAME",
                "AARONFIT_AUTH_PASSWORD_HASH",
                "AARONFIT_ALLOWED_ORIGINS",
                "AARONFIT_GARMIN_READONLY",
            )
        }

        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_garmin_diag.db"
        database._DB_INITIALIZED = False
        database.init_db()

        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-garmin-diag-692"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass692!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.sample_plan = {
            "semana_inicio": "2026-11-30",
            "semana_fin": "2026-12-06",
            "dias": [{"dia": "Lunes", "fecha": "2026-11-30", "tipo": "Carrera", "titulo": "Rodaje"}],
        }
        database.set_setting("locked_weekly_plan", json.dumps(self.sample_plan))

        self.client = TestClient(main.app)
        resp = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass692!"})
        self.assertEqual(resp.status_code, 200)

    def tearDown(self):
        self.client.close()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmpdir.cleanup()

    def test_01_first_401_refreshes_jwt_and_succeeds_on_second_attempt(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", side_effect=["expired_jwt", "fresh_jwt"]) as mock_tok, \
             patch.object(garmin_client.requests, "get", side_effect=[
                 _mock_resp(401),
                 _mock_resp(200, [_fake_garmin_raw_act("9001")]),
             ]) as mock_get:
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["sync_status"], "ok")
            self.assertEqual(res["attempts"], 2)
            self.assertTrue(res["token_refreshed"])
            self.assertEqual(res["http_status"], 200)
            self.assertEqual(res["channel"], "personal_api")
            self.assertEqual(len(res["activities"]), 1)
            self.assertEqual(mock_get.call_count, 2)
            mock_tok.assert_any_call(force_refresh=True)

    def test_02_persistent_401_reports_auth_error_without_looping(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", side_effect=["expired_jwt", "still_bad_jwt"]), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", side_effect=[_mock_resp(401), _mock_resp(401)]) as mock_get:
            res = garmin_client.get_garmin_history_with_diagnostics(limit=30, start=0)
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["attempts"], 2)
            self.assertTrue(res["token_refreshed"])
            self.assertEqual(res["http_status"], 401)
            self.assertEqual(mock_get.call_count, 2)
            self.assertNotIn("GCDC_TEST_KEY", json.dumps(res))
            self.assertNotIn("still_bad_jwt", json.dumps(res))

    def test_03_http_403_reports_auth_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", return_value=_mock_resp(403)):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "auth_error")
            self.assertEqual(res["http_status"], 403)
            self.assertEqual(res["attempts"], 1)

    def test_04_and_05_timeout_and_network_error_report_network_error(self):
        for exc in (requests.Timeout("timed out"), requests.ConnectionError("conn reset")):
            with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
                 patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
                 patch.object(garmin_client, "_get_garth_client", return_value=None), \
                 patch.object(garmin_client, "get_garmin_client", return_value=None), \
                 patch.object(garmin_client.requests, "get", side_effect=exc):
                res = garmin_client.get_garmin_history_with_diagnostics()
                self.assertEqual(res["sync_status"], "network_error")
                self.assertEqual(res["attempts"], 1)

    def test_06_malformed_json_reports_parse_error(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", return_value=_mock_resp(200, json_exc=ValueError("bad json"))):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "parse_error")
            self.assertEqual(res["http_status"], 200)

    def test_07_legitimate_200_empty_list_reports_empty_from_garmin(self):
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", return_value=_mock_resp(200, [])):
            res = garmin_client.get_garmin_history_with_diagnostics()
            self.assertEqual(res["sync_status"], "empty_from_garmin")
            self.assertEqual(res["activities"], [])

    def test_08_existing_activities_no_duplicates_and_no_new_activities_status(self):
        # Seed activity 9001 first
        database.upsert_activities([garmin_client._normalize_garmin_activities([_fake_garmin_raw_act("9001")])[0]])
        with patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
             patch.object(garmin_client.requests, "get", return_value=_mock_resp(200, [_fake_garmin_raw_act("9001")])), \
             patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
             patch.object(garmin_client, "get_garmin_athlete_profile", return_value={}), \
             patch.object(main.wellness_engine, "sync_wellness_range", return_value={"days_synced": 0}):
            r = self.client.get("/api/garmin/sync")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["status"], "no_new_activities")
            self.assertEqual(body["sync_status"], "no_new_activities")
            self.assertEqual(body["inserted_garmin"], 0)
            self.assertEqual(body["already_existing_garmin"], 1)
            self.assertEqual(body["diagnostics"]["channel"], "personal_api")

    def test_09_partial_sync_when_second_batch_fails(self):
        batch0 = [_fake_garmin_raw_act(str(1000 + i)) for i in range(30)]
        with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_ok"), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", side_effect=[
                 _mock_resp(200, batch0),
                 requests.Timeout("batch 1 timeout"),
             ]):
            res = garmin_client.sync_garmin_incremental_with_diagnostics(known_ids=set(), batch_size=30, max_batches=2)
            self.assertEqual(res["sync_status"], "partial")
            self.assertEqual(len(res["activities"]), 30)

    def test_10_11_12_api_compatibility_readonly_and_calendar_untouched(self):
        with patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_TEST_KEY"), \
             patch.object(garmin_client, "_get_personal_api_token", side_effect=["expired", "expired2"]), \
             patch.object(garmin_client, "_get_garth_client", return_value=None), \
             patch.object(garmin_client, "get_garmin_client", return_value=None), \
             patch.object(garmin_client.requests, "get", side_effect=[_mock_resp(401), _mock_resp(401)]), \
             patch.object(garmin_client, "send_workout_to_garmin_watch", side_effect=AssertionError("No Garmin write!")), \
             patch.object(garmin_client, "sync_workout_to_garmin_idempotent", side_effect=AssertionError("No Garmin write!")), \
             patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
             patch.object(garmin_client, "get_garmin_athlete_profile", return_value={}), \
             patch.object(main.wellness_engine, "sync_wellness_range", return_value={"days_synced": 0}):
            r = self.client.get("/api/garmin/sync")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            # Status is explicitly auth_error (never 'ok')
            self.assertEqual(body["status"], "auth_error")
            self.assertEqual(body["sync_status"], "auth_error")
            # Backwards compatible fields present
            for key in ("activities_count", "inserted_garmin", "already_existing_garmin", "inserted_strava", "backfill", "wellness", "wellness_sync", "profile"):
                self.assertIn(key, body)
            # Calendar untouched
            self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.sample_plan)


if __name__ == "__main__":
    unittest.main()
