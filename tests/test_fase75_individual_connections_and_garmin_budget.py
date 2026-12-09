import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import database
import device_providers
import garmin_client
import main


def _mock_resp(ok=True, status_code=200, json_data=None, text_data=""):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    m.json.return_value = json_data if json_data is not None else {}
    m.text = text_data if text_data else json.dumps(m.json.return_value)
    return m


class TestFase75IndividualConnectionsAndGarminBudget(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_token_dir = garmin_client.TOKEN_DIR
        self._orig_key_file = garmin_client.PERSONAL_KEY_FILE
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_fase75.db"
        garmin_client.TOKEN_DIR = Path(self._tmp_dir.name) / "gtokens"
        garmin_client.PERSONAL_KEY_FILE = Path(self._tmp_dir.name) / "gkey"
        database._DB_INITIALIZED = False
        database.init_db()
        garmin_client._GARTH_CLIENT_CACHE["raw"] = None
        garmin_client._GARTH_CLIENT_CACHE["client"] = None
        garmin_client._GARTH_CLIENT_CACHE_BY_USER.clear()
        garmin_client._personal_token_cache["token"] = None
        garmin_client._personal_token_cache["expires_at"] = 0.0
        garmin_client._PERSONAL_TOKEN_CACHE_BY_USER.clear()
        garmin_client._PROFILE_MEM_CACHE["data"] = None
        garmin_client._PROFILE_MEM_CACHE["expires_at"] = 0.0
        garmin_client._PROFILE_MEM_CACHE_BY_USER.clear()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        garmin_client.TOKEN_DIR = self._orig_token_dir
        garmin_client.PERSONAL_KEY_FILE = self._orig_key_file
        self._tmp_dir.cleanup()

    def test_garmin_lazy_migration_and_strict_per_user_isolation(self):
        database.set_setting("garmin_oauth_tokens_json", '{"oauth1_token": {"k": "v"}}')
        database.set_setting("garmin_personal_key", "GCDC_AARON_SECRET_123")

        client = TestClient(main.app)
        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "f75-key", "GARMIN_PERSONAL_API_KEY": ""}, clear=False):
            # 1. Aaron sees migrated Garmin connection without token leakage
            main.app.dependency_overrides[main.require_owner_session] = lambda: "aaron"
            res_a = client.get("/api/devices/providers")
            self.assertEqual(res_a.status_code, 200)
            garmin_a = next(p for p in res_a.json()["providers"] if p["provider"] == "garmin")
            self.assertTrue(garmin_a["connected"])
            self.assertEqual(garmin_a["account_label"], "Aarón")
            dump_a = json.dumps(res_a.json())
            self.assertNotIn("GCDC_AARON_SECRET_123", dump_a)
            self.assertNotIn("oauth1_token", dump_a)
            self.assertNotIn("access_token_enc", dump_a)

            # Verify legacy app_settings remained intact while device_connections is populated
            self.assertEqual(database.get_setting("garmin_personal_key"), "GCDC_AARON_SECRET_123")
            dc_a = database.get_device_connection_oauth("aaron", "garmin")
            self.assertIsNotNone(dc_a)
            self.assertTrue(dc_a["access_token_enc"].startswith("enc:v1:"))
            self.assertTrue(dc_a["refresh_token_enc"].startswith("enc:v1:"))

            # 2. User 'maria' MUST NOT see Aaron's Garmin session or profile
            main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"
            res_m = client.get("/api/devices/providers")
            self.assertEqual(res_m.status_code, 200)
            garmin_m = next(p for p in res_m.json()["providers"] if p["provider"] == "garmin")
            self.assertFalse(garmin_m["connected"])
            st_m = client.get("/api/garmin/status").json()
            self.assertFalse(st_m["connected"])
            self.assertEqual(st_m["profile"], {})

            # 3. Connecting Maria's own GCDC_ key isolates it under 'maria'
            with patch.object(garmin_client, "_get_personal_api_token", return_value="jwt_maria"):
                set_m = client.post("/api/garmin/set-key", json={"api_key": "GCDC_MARIA_999"})
                self.assertEqual(set_m.status_code, 200)
                self.assertEqual(set_m.json()["status"], "connected")
            self.assertEqual(garmin_client.get_saved_personal_key(user_id="maria"), "GCDC_MARIA_999")
            self.assertEqual(garmin_client.get_saved_personal_key(user_id="aaron"), "GCDC_AARON_SECRET_123")

    def test_garmin_api_budget_db_only_reads_and_cooldowns(self):
        database.upsert_activities([
            {
                "id": "g_100",
                "fecha": "2026-12-08T08:00:00",
                "tipo": "Carrera",
                "nombre": "Rodaje DB",
                "distancia_km": 10.0,
                "duracion_min": 50.0,
                "fuente": "Garmin Connect",
                "user_id": "aaron",
            }
        ], user_id="aaron")

        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "f75-key", "GARMIN_PERSONAL_API_KEY": ""}, clear=False):
            database.set_setting("garmin_oauth_tokens_json", '{"oauth1_token.json": "{}"}')
            main.app.dependency_overrides[main.require_owner_session] = lambda: "aaron"
            client = TestClient(main.app)

            # Navigation endpoints must make ZERO external Garmin HTTP calls
            with patch.object(garmin_client, "get_garmin_client", side_effect=AssertionError("Garmin HTTP forbidden on read")), \
                 patch.object(garmin_client, "_get_garth_client", side_effect=AssertionError("Garth HTTP forbidden on read")):
                self.assertEqual(client.get("/api/garmin/status").status_code, 200)
                self.assertEqual(client.get("/api/dashboard/summary").status_code, 200)
                self.assertEqual(client.get("/recomendacion-hoy").status_code, 200)
                plan = main._get_or_create_locked_weekly_plan([], None, force_rebuild=False)
                self.assertIn("dias", plan)

            # First sync succeeds and activates 5-min manual cooldown; second sync throttles with 0 Garmin HTTP calls
            with patch.object(garmin_client, "sync_garmin_incremental_with_diagnostics", return_value={"activities": [], "sync_status": "ok"}), \
                 patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
                 patch.object(garmin_client, "get_garmin_athlete_profile", return_value={"nombre": "Aarón"}), \
                 patch("wellness_engine.sync_wellness_range", return_value={"days_synced": 0}):
                s1 = client.get("/api/garmin/sync").json()
                self.assertIn(s1["status"], ("ok", "no_new_activities", "empty_from_garmin"))

            with patch.object(garmin_client, "sync_garmin_incremental_with_diagnostics", side_effect=AssertionError("Throttled sync must not call Garmin")):
                s2 = client.get("/api/garmin/sync").json()
                self.assertEqual(s2["status"], "throttled")
                self.assertTrue(s2["throttled"])
                self.assertGreater(s2["retry_after_sec"], 0)

            # 429 triggers 15-min (900s) circuit breaker
            garmin_client.record_garmin_sync_window(user_id="aaron", hit_429=True, error_msg="429 Too Many Requests")
            b_429 = garmin_client.check_garmin_sync_budget(user_id="aaron", manual=True, force=True)
            self.assertFalse(b_429["allowed"])
            self.assertEqual(b_429["reason"], "rate_limit_429")
            self.assertGreater(b_429["retry_after_sec"], 800)

        # Verify static/app.js removed silent /api/garmin/sync in dashboard metrics rendering
        with open("static/app.js", "r", encoding="utf-8") as fh:
            app_js = fh.read()
        self.assertEqual(app_js.count('"/api/garmin/sync"'), 1)

    def test_strava_intervals_polar_real_oauth_provenance_and_disconnect(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"

        # Seed existing higher-priority Garmin activity to verify Strava does NOT overwrite it
        database.upsert_activities([
            {
                "id": "garmin_900",
                "fecha": "2026-12-08T08:00:00",
                "tipo": "Carrera",
                "nombre": "Garmin Rodaje Original",
                "distancia_km": 10.0,
                "duracion_min": 50.0,
                "desnivel_m": 120.0,
                "frecuencia_cardiaca_media": 152,
                "fuente": "Garmin Connect",
                "user_id": "maria",
            }
        ], user_id="maria")

        with patch.dict(os.environ, {
            "AARONFIT_TOKEN_ENCRYPTION_KEY": "f75-key",
            "STRAVA_CLIENT_ID": "scid",
            "STRAVA_CLIENT_SECRET": "ssec",
            "INTERVALS_ICU_CLIENT_ID": "icid",
            "INTERVALS_ICU_CLIENT_SECRET": "isec",
            "POLAR_CLIENT_ID": "pcid",
            "POLAR_CLIENT_SECRET": "psec",
        }):
            # --- 1. STRAVA ---
            st_state = device_providers.create_oauth_state("maria", "strava")
            with patch("device_providers.requests.post", return_value=_mock_resp(json_data={
                "access_token": "st_acc_1", "refresh_token": "st_ref_1", "expires_in": 3600,
                "athlete": {"id": 4455, "username": "maria_strava"},
            })):
                cb = client.get(f"/api/devices/strava/callback?code=c1&state={st_state}&format=json")
                self.assertEqual(cb.status_code, 200)

            with patch("device_providers.requests.get", side_effect=[
                _mock_resp(json_data=[
                    {
                        "id": 111, "name": "Garmin Rodaje Original", "type": "Run",
                        "start_date_local": "2026-12-08T08:00:00", "distance": 10050, "moving_time": 3000,
                        "total_elevation_gain": 999, "average_heartrate": 199, "map": {},
                    },
                    {
                        "id": 222, "name": "Strava Nueva", "type": "Run",
                        "start_date_local": "2026-12-09T07:00:00", "distance": 5000, "moving_time": 1500,
                        "total_elevation_gain": 45, "average_heartrate": 148, "map": {},
                    },
                ])
            ]):
                syn = client.post("/api/devices/strava/sync").json()
                self.assertEqual(syn["fetched"], 1)
                self.assertEqual(syn["dedup_skipped"], 1)

            acts_m = database.get_all_activities(limit=20, user_id="maria")
            by_ext = {a["external_id"]: a for a in acts_m}
            self.assertEqual(by_ext["garmin_900"]["elevation_gain"], 120.0)
            self.assertEqual(by_ext["strava_222"]["source"], "Strava")
            self.assertEqual(by_ext["strava_222"]["elevation_gain"], 45.0)
            self.assertEqual(by_ext["strava_222"]["avg_hr"], 148)

            with patch("device_providers.requests.post", return_value=_mock_resp(status_code=200)) as m_deauth:
                disc = client.delete("/api/devices/strava")
                self.assertEqual(disc.status_code, 200)
                self.assertTrue(disc.json()["revoked_upstream"])
                self.assertIn("oauth/deauthorize", m_deauth.call_args.args[0])

            # --- 2. INTERVALS.ICU ---
            iv_state = device_providers.create_oauth_state("maria", "intervals_icu")
            with patch("device_providers.requests.post", return_value=_mock_resp(json_data={
                "access_token": "iv_acc_1", "scope": "ACTIVITY:READ,WELLNESS:READ",
            })), patch("device_providers.requests.get", return_value=_mock_resp(json_data={
                "id": "i777", "name": "María Intervals",
            })):
                cb_iv = client.get(f"/api/devices/intervals_icu/callback?code=c2&state={iv_state}&format=json")
                self.assertEqual(cb_iv.status_code, 200)

            with patch("device_providers.requests.get", side_effect=[
                _mock_resp(json_data=[{
                    "id": "act9", "start_date_local": "2026-12-07T18:00:00", "type": "Ride",
                    "name": "Intervals Bici", "distance": 32000, "moving_time": 3600,
                    "total_elevation_gain": 410, "average_hr": 144, "icu_average_watts": 215,
                }]),
                _mock_resp(json_data=[{"id": "2026-12-07", "restingHR": 52, "hrv": 64}]),
            ]):
                syn_iv = client.post("/api/devices/intervals_icu/sync").json()
                self.assertEqual(syn_iv["fetched"], 1)
                self.assertEqual(syn_iv["wellness_days"], 1)

            acts_m2 = {a["external_id"]: a for a in database.get_all_activities(limit=20, user_id="maria")}
            self.assertEqual(acts_m2["intervals_act9"]["source"], "Intervals.icu")
            self.assertEqual(acts_m2["intervals_act9"]["elevation_gain"], 410.0)
            self.assertEqual(acts_m2["intervals_act9"]["avg_power_w"], 215.0)

            # 401 from Intervals moves connection state to 'revoked'
            with patch("device_providers.requests.get", return_value=_mock_resp(ok=False, status_code=401)):
                with self.assertRaises(PermissionError):
                    device_providers.sync_provider_activities("maria", "intervals_icu")
            self.assertEqual(database.get_device_connection_oauth("maria", "intervals_icu")["status"], "revoked")

            # --- 3. POLAR FLOW ---
            po_state = device_providers.create_oauth_state("maria", "polar")
            # Failed verification prevents marking connected
            with patch("device_providers.requests.post", side_effect=[
                _mock_resp(json_data={"access_token": "po_acc_bad", "x_user_id": 888, "expires_in": 3600}),
                _mock_resp(ok=True, status_code=201, json_data={"polar-user-id": 888}),
            ]), patch("device_providers.requests.get", return_value=_mock_resp(ok=False, status_code=403)):
                cb_bad = client.get(f"/api/devices/polar/callback?code=c3&state={po_state}&format=json")
                self.assertEqual(cb_bad.status_code, 400)
                self.assertEqual(database.get_device_connection_oauth("maria", "polar")["status"], "error")

            # Successful Polar register + read verification -> connected -> disconnect deauthorizes
            po_state2 = device_providers.create_oauth_state("maria", "polar")
            with patch("device_providers.requests.post", side_effect=[
                _mock_resp(json_data={"access_token": "po_acc_ok", "x_user_id": 888, "expires_in": 3600}),
                _mock_resp(ok=False, status_code=409, json_data={}),  # already registered
            ]), patch("device_providers.requests.get", return_value=_mock_resp(ok=True, status_code=200, json_data={
                "first-name": "Maria", "last-name": "Runner",
            })):
                cb_ok = client.get(f"/api/devices/polar/callback?code=c4&state={po_state2}&format=json")
                self.assertEqual(cb_ok.status_code, 200)
                self.assertEqual(database.get_device_connection_oauth("maria", "polar")["account_label"], "Maria Runner")

            with patch("device_providers.requests.delete", return_value=_mock_resp(ok=True, status_code=204)) as m_del:
                disc_po = client.delete("/api/devices/polar")
                self.assertEqual(disc_po.status_code, 200)
                self.assertTrue(disc_po.json()["revoked_upstream"])
                self.assertIn("/v3/users/888", m_del.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
