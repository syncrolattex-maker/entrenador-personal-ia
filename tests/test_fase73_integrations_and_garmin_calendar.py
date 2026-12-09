import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import database
import device_providers
import garmin_client
import main


class TestFase73IntegrationsAndGarminCalendar(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_fase73.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.app.dependency_overrides[main.require_owner_session] = lambda: "aaron"

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_stale_local_workout_id_missing_in_garmin_recreates_and_schedules(self):
        workout = {
            "local_session_id": "weekly:2026-12-10:Carrera",
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-10",
            "titulo": "Rodaje Base 8K",
            "phases": [{"tipo": "warmup", "duracion_min": 10}, {"tipo": "active", "duracion_min": 30}],
        }
        payload = garmin_client._build_garmin_connect_workout_json(workout)
        fp = garmin_client.compute_workout_fingerprint(payload)
        ch = garmin_client.compute_workout_content_hash(payload)

        # Pre-seed stale workout_id "999999" that no longer exists in Garmin library
        database.upsert_garmin_workout_sync(
            "default",
            workout["local_session_id"],
            fp,
            ch,
            garmin_workout_id="999999",
            upload_status="already_exists",
            schedule_status="pending",
            synced=True,
        )

        post_calls = []

        def fake_api_call(adapter, path, method="GET", json_body=None, params=None):
            if method == "POST" and path == "/workout-service/workout":
                post_calls.append(("create", path))
                return {"workoutId": 777001}
            if method == "POST" and path == "/workout-service/schedule/777001":
                post_calls.append(("schedule", path))
                return {"workoutScheduleId": 888001}
            raise AssertionError(f"Unexpected call: {method} {path}")

        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "0"}), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value={"kind": "garth", "client": object()}), \
             patch.object(garmin_client, "list_garmin_workouts_paginated", return_value=[]), \
             patch.object(garmin_client, "get_garmin_scheduled_workouts", return_value=[]), \
             patch.object(garmin_client, "_api_call", side_effect=fake_api_call):
            res = garmin_client.sync_workout_to_garmin_idempotent(workout, target_date="2026-12-10", schedule=True)

        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["workout_id"], "777001")
        self.assertEqual(res["schedule_id"], "888001")
        self.assertEqual(post_calls, [("create", "/workout-service/workout"), ("schedule", "/workout-service/schedule/777001")])

    def test_unknown_schedule_status_ignores_stale_calendar_cache_and_reconciles(self):
        workout = {
            "local_session_id": "weekly:2026-12-11:Carrera",
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-11",
            "titulo": "Series 5x1000",
            "phases": [{"tipo": "active", "duracion_min": 25}],
        }
        payload = garmin_client._build_garmin_connect_workout_json(workout)
        fp = garmin_client.compute_workout_fingerprint(payload)
        ch = garmin_client.compute_workout_content_hash(payload)

        database.upsert_garmin_workout_sync(
            "default",
            workout["local_session_id"],
            fp,
            ch,
            garmin_workout_id="555001",
            scheduled_date="2026-12-11",
            upload_status="uploaded",
            schedule_status="unknown",
        )

        lib_item = dict(payload)
        lib_item["workoutId"] = 555001

        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "0"}), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value={"kind": "garth", "client": object()}), \
             patch.object(garmin_client, "list_garmin_workouts_paginated", return_value=[lib_item]), \
             patch.object(garmin_client, "get_garmin_scheduled_workouts", return_value=[{"workout_id": "555001", "schedule_id": "99001", "date": "2026-12-11"}]), \
             patch.object(garmin_client, "_api_call", side_effect=AssertionError("No POST allowed")):
            # Pass empty stale calendar_cache=[] to verify fresh calendar query is forced
            res = garmin_client.sync_workout_to_garmin_idempotent(
                workout, target_date="2026-12-11", schedule=True, calendar_cache=[]
            )

        self.assertEqual(res["status"], "already_scheduled")
        self.assertEqual(res["schedule_id"], "99001")

    def test_sync_weekly_plan_sessions_persists_all_garmin_sync_fields_in_locked_plan(self):
        plan = {
            "semana_inicio": "2026-12-07",
            "dias": [
                {
                    "dia": "Lunes",
                    "fecha": "2026-12-07",
                    "tipo": "Carrera",
                    "titulo": "Rodaje Suave",
                    "phases": [{"tipo": "active", "duracion_min": 35}],
                }
            ],
        }
        database.set_setting("locked_weekly_plan", json.dumps(plan))

        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "0"}), \
             patch.object(garmin_client, "has_garmin_write_session", return_value=True), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value={"kind": "garth", "client": object()}), \
             patch.object(garmin_client, "list_garmin_workouts_paginated", return_value=[]), \
             patch.object(garmin_client, "get_garmin_scheduled_workouts", return_value=[]), \
             patch.object(garmin_client, "sync_workout_to_garmin_idempotent", return_value={
                 "status": "sent",
                 "workout_id": "321001",
                 "schedule_id": "654001",
                 "upload_status": "uploaded",
                 "schedule_status": "scheduled",
             }):
            out = main._sync_weekly_plan_sessions(plan)

        self.assertEqual(out["summary"]["uploaded_count"], 1)
        self.assertEqual(out["summary"]["scheduled_new_count"], 1)
        saved = json.loads(database.get_setting("locked_weekly_plan"))
        day0 = saved["dias"][0]
        self.assertEqual(day0["garmin_workout_id"], "321001")
        self.assertEqual(day0["garmin_schedule_id"], "654001")
        self.assertTrue(day0["garmin_scheduled"])
        self.assertEqual(day0["garmin_upload_status"], "uploaded")
        self.assertEqual(day0["garmin_schedule_status"], "scheduled")

    def test_intervals_icu_and_polar_real_sync_incremental_and_disconnect_clears_tokens(self):
        with patch.dict(os.environ, {
            "AARONFIT_TOKEN_ENCRYPTION_KEY": "f73-test-key",
            "INTERVALS_ICU_CLIENT_ID": "iv_cid",
            "INTERVALS_ICU_CLIENT_SECRET": "iv_csec",
            "POLAR_CLIENT_ID": "po_cid",
            "POLAR_CLIENT_SECRET": "po_csec",
        }):
            iv = device_providers.REGISTRY.get("intervals_icu")
            po = device_providers.REGISTRY.get("polar")
            self.assertTrue(iv.is_configured())
            self.assertTrue(po.is_configured())

            database.upsert_device_connection_oauth(
                "user_b",
                "intervals_icu",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("iv-tok-1"),
                last_sync_at="2026-12-01T10:00:00+00:00",
            )

            mock_iv_resp = MagicMock(ok=True, status_code=200)
            mock_iv_resp.json.return_value = [
                {
                    "id": "i900",
                    "start_date_local": "2026-12-08T07:30:00",
                    "type": "Run",
                    "name": "Intervals Tempo",
                    "distance": 10500,
                    "moving_time": 2880,
                    "total_elevation_gain": 90,
                    "average_hr": 156,
                }
            ]
            with patch("device_providers.requests.get", return_value=mock_iv_resp) as m_get:
                sync_res = device_providers.sync_provider_activities("user_b", "intervals_icu")
                self.assertEqual(sync_res["fetched"], 1)
                self.assertEqual(m_get.call_args_list[0].kwargs["params"]["oldest"], "2026-12-01")

            # User isolation: aaron must not see user_b's intervals_icu connection
            aaron_matrix = {p["provider"]: p for p in device_providers.REGISTRY.get_user_provider_matrix("aaron")}
            self.assertFalse(aaron_matrix["intervals_icu"]["connected"])

            # Disconnect clears encrypted tokens
            self.assertTrue(database.disconnect_device_connection("user_b", "intervals_icu"))
            raw_after = database.get_device_connection_oauth("user_b", "intervals_icu")
            self.assertEqual(raw_after["status"], "disconnected")
            self.assertIsNone(raw_after["access_token_enc"])
            self.assertIsNone(raw_after["refresh_token_enc"])

            # Polar AccessLink Basic Auth + exercises normalization
            mock_po_resp = MagicMock(ok=True, status_code=200)
            mock_po_resp.json.return_value = [
                {
                    "id": "p555",
                    "start_time": "2026-12-08T09:00:00Z",
                    "sport": "RUNNING",
                    "detailed_sport_info": "Polar Trail",
                    "distance": 8200,
                    "duration": "PT42M30S",
                    "ascent": 180,
                    "heart_rate": {"average": 149, "maximum": 172},
                }
            ]
            with patch("device_providers.requests.get", return_value=mock_po_resp):
                po_acts = po.fetch_activities("po-tok-1")
                self.assertEqual(len(po_acts), 1)
                self.assertEqual(po_acts[0]["id"], "polar_p555")
                self.assertEqual(po_acts[0]["duracion_min"], 42.5)
                self.assertEqual(po_acts[0]["distancia_km"], 8.2)

    def test_garth_oauth2_distributed_refresh_persists_and_sets_429_cooldown(self):
        database.set_setting("garmin_oauth_tokens_json", '{"oauth1_token": {}}')

        fake_tok_expired = MagicMock(expired=True)
        fake_client = MagicMock()
        fake_client.oauth2_token = fake_tok_expired
        fake_client.oauth1_token = object()
        fake_client.dumps.return_value = '{"oauth2_token": "fresh_tok"}'

        def do_refresh():
            fake_client.oauth2_token = MagicMock(expired=False)

        fake_client.refresh_oauth2.side_effect = do_refresh

        with patch.object(garmin_client, "HAS_GARTH", True):
            ok = garmin_client._ensure_garth_oauth2_fresh_and_persisted(fake_client, force_refresh=False)
        self.assertTrue(ok)
        self.assertEqual(fake_client.refresh_oauth2.call_count, 1)
        self.assertEqual(database.get_setting("garmin_oauth_tokens_json"), '{"oauth2_token": "fresh_tok"}')

        # 429 cooldown behavior
        fake_client_429 = MagicMock()
        fake_client_429.oauth2_token = MagicMock(expired=True)
        fake_client_429.oauth1_token = object()
        fake_client_429.refresh_oauth2.side_effect = RuntimeError("429 Too Many Requests")
        with patch.object(garmin_client, "HAS_GARTH", True):
            ok_429 = garmin_client._ensure_garth_oauth2_fresh_and_persisted(fake_client_429, force_refresh=False)
        self.assertFalse(ok_429)
        self.assertTrue(float(database.get_setting("garmin_oauth_429_until")) > 0)
        # Subsequent background check respects cooldown and does not call refresh_oauth2 again
        with patch.object(garmin_client, "HAS_GARTH", True):
            ok_cool = garmin_client._ensure_garth_oauth2_fresh_and_persisted(fake_client_429, force_refresh=False)
        self.assertFalse(ok_cool)
        self.assertEqual(fake_client_429.refresh_oauth2.call_count, 1)

        # Regression test: _get_garth_client() must not deadlock when oauth2_token is expired
        database.set_setting("garmin_oauth_429_until", "")
        garmin_client._GARTH_CLIENT_CACHE["raw"] = None
        garmin_client._GARTH_CLIENT_CACHE["client"] = None
        fake_loaded = MagicMock()
        fake_loaded.oauth2_token = MagicMock(expired=True)
        fake_loaded.oauth1_token = object()
        fake_loaded.dumps.return_value = '{"oauth2_token": "reloaded"}'
        fake_loaded.refresh_oauth2.side_effect = lambda: setattr(fake_loaded, "oauth2_token", MagicMock(expired=False))
        with patch.object(garmin_client, "HAS_GARTH", True), \
             patch("garmin_client.garth.Client", return_value=fake_loaded):
            c = garmin_client._get_garth_client(allow_login=False)
        self.assertIs(c, fake_loaded)
        self.assertEqual(fake_loaded.refresh_oauth2.call_count, 1)


if __name__ == "__main__":
    unittest.main()
