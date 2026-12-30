import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import auth
import database
import device_providers
import garmin_client
import main


def _mock_resp(ok=True, status_code=200, json_data=None, text_data=""):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    if json_data is not None:
        m.json.return_value = json_data
        m.content = json.dumps(json_data).encode("utf-8")
        m.text = text_data or json.dumps(json_data)
    else:
        m.json.return_value = {}
        m.content = b"" if not text_data else text_data.encode("utf-8")
        m.text = text_data
    return m


class TestIntervalsPersonalApiKeyBridge(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_token_dir = garmin_client.TOKEN_DIR
        self._orig_key_file = garmin_client.PERSONAL_KEY_FILE
        self._orig_readonly = os.environ.get("AARONFIT_GARMIN_READONLY")

        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_intervals_bridge.db"
        garmin_client.TOKEN_DIR = Path(self._tmp_dir.name) / "gtokens"
        garmin_client.PERSONAL_KEY_FILE = Path(self._tmp_dir.name) / "gkey"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        garmin_client.TOKEN_DIR = self._orig_token_dir
        garmin_client.PERSONAL_KEY_FILE = self._orig_key_file
        if self._orig_readonly is None:
            os.environ.pop("AARONFIT_GARMIN_READONLY", None)
        else:
            os.environ["AARONFIT_GARMIN_READONLY"] = self._orig_readonly
        self._tmp_dir.cleanup()

    def test_01_connect_personal_apikey_validates_basic_auth_and_rejects_invalid_cleanly(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        secret_key = "iv_secret_key_998877"
        expected_b64 = base64.b64encode(f"API_KEY:{secret_key}".encode("utf-8")).decode("ascii")
        seen_headers = []

        def _fake_get(url, headers=None, timeout=None, **kwargs):
            seen_headers.append(headers or {})
            return _mock_resp(ok=True, status_code=200, json_data={"id": "i12345", "name": "Aarón"})

        with patch("device_providers.requests.get", side_effect=_fake_get):
            ok_res = client.post("/api/devices/intervals_icu/connect-token", json={"access_token": secret_key})

        self.assertEqual(ok_res.status_code, 200)
        self.assertEqual(seen_headers[0].get("Authorization"), f"Basic {expected_b64}")
        row = database.get_device_connection_oauth("aaron", "intervals_icu")
        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["auth_type"], "api_key")
        self.assertEqual(row["external_user_id"], "i12345")
        self.assertEqual(device_providers.decrypt_oauth_token(row["access_token_enc"]), f"apikey:{secret_key}")

        # 401 rejection never leaks key in response
        with patch(
            "device_providers.requests.get",
            return_value=_mock_resp(ok=False, status_code=401, json_data={"error": "unauthorized"}),
        ):
            bad_res = client.post("/api/devices/intervals_icu/connect-token", json={"access_token": "wrong_secret_555"})
        self.assertEqual(bad_res.status_code, 400)
        self.assertNotIn("wrong_secret_555", bad_res.text)

        # Ensure sanitize strips Basic and apikey:
        sanitized = device_providers._sanitize_provider_error(f"fail Basic {expected_b64} apikey:{secret_key}")
        self.assertNotIn(expected_b64, sanitized)
        self.assertNotIn(secret_key, sanitized)

    def test_02_read_activities_and_wellness_with_personal_apikey(self):
        raw_key = "read_key_12345"
        expected_b64 = base64.b64encode(f"API_KEY:{raw_key}".encode("utf-8")).decode("ascii")
        database.upsert_device_connection_oauth(
            "aaron",
            "intervals_icu",
            status="connected",
            auth_type="api_key",
            access_token_enc=device_providers.encrypt_oauth_token(f"apikey:{raw_key}"),
            external_user_id="i777",
        )
        seen_auths = []

        def _fake_get(url, headers=None, params=None, timeout=None):
            seen_auths.append((url, (headers or {}).get("Authorization")))
            if url.endswith("/activities"):
                return _mock_resp(
                    ok=True,
                    status_code=200,
                    json_data=[{
                        "id": "act1",
                        "type": "Run",
                        "name": "Rodaje Intervals",
                        "start_date_local": "2026-12-08T08:00:00",
                        "distance": 8200,
                        "moving_time": 2700,
                        "total_elevation_gain": 75,
                        "average_hr": 146,
                    }],
                )
            if url.endswith("/wellness"):
                return _mock_resp(ok=True, status_code=200, json_data=[{"id": "2026-12-08", "hrv": 58, "restingHR": 50}])
            return _mock_resp(ok=False, status_code=404)

        prov = device_providers.REGISTRY.get("intervals_icu")
        tok = device_providers.ensure_valid_access_token("aaron", "intervals_icu")
        self.assertEqual(tok, f"apikey:{raw_key}")

        with patch("device_providers.requests.get", side_effect=_fake_get):
            acts = prov.fetch_activities(tok, since="2026-12-01")
            well = prov.fetch_wellness(tok, oldest="2026-12-01")

        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["distancia_km"], 8.2)
        self.assertEqual(well[0]["hrv"], 58)
        self.assertEqual(seen_auths[0][1], f"Basic {expected_b64}")
        self.assertEqual(seen_auths[1][1], f"Basic {expected_b64}")

    def test_03_structured_workout_builder_uniform_targets_no_mixing(self):
        prov = device_providers.REGISTRY.get("intervals_icu")

        # 1. Run with pace on every phase -> pure /km Pace targets, zero % HR, canonical {franja} ID + legacy migration
        run_pace = prov._build_intervals_event_payload({
            "local_session_id": "aaronfit:weekly:2026-12-10:s1",
            "franja": "s1",
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-10",
            "titulo": "Tempo Runna",
            "phases": [
                {"name": "Calentamiento Z1-Z2", "type": "WARMUP", "duration_seconds": 600, "target_pace": "6:00 - 6:20"},
                {"name": "Bloque Tempo", "type": "WORK", "duration_seconds": 1200, "target_pace": "4:45 - 5:00"},
                {"name": "Enfriamiento", "type": "COOLDOWN", "duration_seconds": 300, "target_pace": "6:15 - 6:40"},
            ],
        })
        self.assertEqual(run_pace["type"], "Run")
        self.assertEqual(run_pace["external_id"], "aaronfit:weekly:2026-12-10:s1")
        self.assertIn("/km Pace", run_pace["description"])
        self.assertNotIn("% HR", run_pace["description"])

        run_pm = prov._build_intervals_event_payload({
            "local_session_id": "weekly:2026-12-10:Carrera",
            "franja": "s2",
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-10",
            "titulo": "Doble Sesión",
        })
        self.assertEqual(run_pm["external_id"], "aaronfit:weekly:2026-12-10:s2")

        # 2. Run with mixed/incomplete pace -> uniform % HR across all steps (never mixes Pace and HR)
        run_hr = prov._build_intervals_event_payload({
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-11",
            "titulo": "Intervalos Sin Ritmo Completo",
            "phases": [
                {"name": "Calentamiento", "type": "WARMUP", "duration_seconds": 480, "target_pace": "6:00 - 6:20"},
                {"name": "Intervalo 1", "type": "WORK", "duration_seconds": 180},
                {"name": "Enfriamiento", "type": "COOLDOWN", "duration_seconds": 300},
            ],
        })
        self.assertNotIn("/km Pace", run_hr["description"])
        self.assertIn("55-68% HR", run_hr["description"])
        self.assertIn("80-88% HR", run_hr["description"])

        # 3. Ride & WeightTraining
        ride_ev = prov._build_intervals_event_payload({
            "tipo_sesion": "Ciclismo",
            "fecha": "2026-12-12",
            "titulo": "Rodaje Bici",
            "phases": [
                {"name": "Calentamiento", "type": "WARMUP", "duration_seconds": 600, "target_pace": "140-165 W"},
                {"name": "Bloque Aeróbico", "type": "WORK", "duration_seconds": 2400, "target_pace": "180-210 W"},
                {"name": "Vuelta calma", "type": "COOLDOWN", "duration_seconds": 300, "target_pace": "120-140 W"},
            ],
        })
        self.assertEqual(ride_ev["type"], "Ride")
        self.assertIn("180-210W", ride_ev["description"])

        str_ev = prov._build_intervals_event_payload({
            "tipo_sesion": "Fuerza",
            "fecha": "2026-12-13",
            "titulo": "Fuerza Core + Pierna",
            "duracion_min": 30,
            "ejercicios": [{"nombre": "Sentadilla", "series": 3, "repeticiones": 12}],
        })
        self.assertEqual(str_ev["type"], "WeightTraining")
        self.assertIn("Sentadilla: 3x12", str_ev["description"])

    def test_04_send_workout_and_weekly_sync_route_through_intervals_without_garth(self):
        os.environ["AARONFIT_GARMIN_READONLY"] = "0"
        database.upsert_device_connection_oauth(
            "aaron",
            "intervals_icu",
            status="connected",
            auth_type="api_key",
            access_token_enc=device_providers.encrypt_oauth_token("apikey:bridge_key_777"),
            external_user_id="i999",
        )
        from datetime import date, timedelta
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        dias_7 = [
            {
                "dia": "Lunes",
                "fecha": monday.isoformat(),
                "tipo": "Carrera",
                "titulo": "Tempo 9 km",
                "detalle": "Rodaje controlado",
                "duracion_min": 50,
                "completado": False,
                "cancelado": False,
                "phases": [{"name": "Bloque", "type": "WORK", "duration_seconds": 3000}],
            }
        ] + [
            {
                "dia": f"Dia {i+2}",
                "fecha": (monday + timedelta(days=i + 1)).isoformat(),
                "tipo": "Descanso",
                "titulo": "Descanso Total",
                "detalle": "Recuperación",
                "completado": False,
                "cancelado": False,
            }
            for i in range(6)
        ]
        sample_plan = {
            "semana_inicio": monday.isoformat(),
            "dias": dias_7,
        }
        database.set_setting("locked_weekly_plan", json.dumps(sample_plan))

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        post_calls = []

        def _fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            post_calls.append((url, headers, json))
            res_items = [
                {"id": 5000 + i, "external_id": item.get("external_id")}
                for i, item in enumerate(json or [])
            ]
            return _mock_resp(ok=True, status_code=200, json_data=res_items)

        with patch("device_providers.requests.get", return_value=_mock_resp(ok=True, status_code=200, json_data=[])), \
             patch("device_providers.requests.post", side_effect=_fake_post), \
             patch("garmin_client._get_official_oauth2_token", return_value=None), \
             patch("garmin_client.send_workout_to_garmin_watch", side_effect=AssertionError("garth must not be called")), \
             patch("main._sync_weekly_plan_sessions", side_effect=AssertionError("garth weekly sync must not be called")), \
             patch("main._refresh_locked_plan_progress", side_effect=lambda lp, _h: lp), \
             patch("main.get_intervals_history", return_value=[]):
            r_single = client.post(
                "/api/garmin/send-workout",
                json={"tipo_sesion": "Carrera", "fecha": "2026-12-10", "titulo": "Tempo 9 km"},
            )
            self.assertEqual(r_single.status_code, 200)
            self.assertEqual(r_single.json()["status"], "sent")
            self.assertEqual(r_single.json()["method"], "intervals_icu_bridge")

            r_week = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(r_week.status_code, 200)
            wk_json = r_week.json()
            self.assertEqual(wk_json["status"], "ok")
            self.assertEqual(wk_json["sync_summary"]["uploaded_count"], 1)
            self.assertTrue(wk_json["plan"]["dias"][0]["garmin_scheduled"])
            self.assertEqual(wk_json["plan"]["dias"][0]["garmin_schedule_id"], "icu:5000")

        self.assertEqual(len(post_calls), 2)
        for u, _, _ in post_calls:
            self.assertEqual(u, "https://intervals.icu/api/v1/athlete/0/events/bulk?upsert=true")

        # Readonly lock STILL blocks writes even with Intervals.icu bridge connected
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"
        r_ro = client.post("/api/garmin/send-workout", json={"tipo_sesion": "Carrera"})
        self.assertEqual(r_ro.status_code, 200)
        self.assertEqual(r_ro.json()["status"], "readonly_blocked")

    def test_05_user_isolation_intervals_bridge_not_shared_across_users(self):
        database.upsert_device_connection_oauth(
            "aaron",
            "intervals_icu",
            status="connected",
            auth_type="api_key",
            access_token_enc=device_providers.encrypt_oauth_token("apikey:aaron_only_key"),
            external_user_id="i111",
        )
        self.assertTrue(device_providers.has_intervals_write_bridge("aaron"))
        self.assertFalse(device_providers.has_intervals_write_bridge("otro_atleta"))

    def test_06_intervals_activity_polyline_import_and_detail_backfill(self):
        prov = device_providers.REGISTRY.get("intervals_icu")
        tok = "apikey:poly_key_123"
        sample_coords = [[40.4168, -3.7038], [40.4175, -3.7025], [40.4182, -3.7012]]

        def _fake_get(url, headers=None, params=None, timeout=None, **kwargs):
            if url.endswith("/activities"):
                return _mock_resp(ok=True, status_code=200, json_data=[{
                    "id": "i777888",
                    "type": "Run",
                    "name": "Rodaje Retiro",
                    "start_date_local": "2026-12-30T08:30:00",
                    "distance": 6200,
                    "moving_time": 1800,
                    "start_latlng": [40.4168, -3.7038],
                }])
            if url.endswith("/activities/i777888/map"):
                return _mock_resp(ok=True, status_code=200, json_data={"latlngs": sample_coords})
            return _mock_resp(ok=False, status_code=404, json_data={})

        with patch("device_providers.requests.get", side_effect=_fake_get):
            acts = prov.fetch_activities(tok, since="2026-12-29")
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["polyline"], sample_coords)

        # Existing activity saved without polyline should backfill on /api/activities/{external_id}
        database.upsert_activities([{
            "id": "intervals_i777888",
            "fecha": "2026-12-30T08:30:00",
            "tipo": "Carrera",
            "nombre": "Rodaje Retiro",
            "distancia_km": 6.2,
            "duracion_min": 30.0,
            "fuente": "Intervals.icu",
        }], user_id="aaron")
        database.upsert_device_connection_oauth(
            "aaron",
            "intervals_icu",
            status="connected",
            auth_type="api_key",
            access_token_enc=device_providers.encrypt_oauth_token(tok),
            external_user_id="i111",
        )
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)
        with patch("device_providers.requests.get", side_effect=_fake_get):
            r_det = client.get("/api/activities/intervals_i777888")
        self.assertEqual(r_det.status_code, 200)
        self.assertEqual(r_det.json()["polyline"], sample_coords)

    def test_07_429_cooldown_uses_env_intervals_bridge_and_wellness(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        def _fake_get(url, headers=None, params=None, timeout=None, **kwargs):
            if url.endswith("/activities"):
                return _mock_resp(ok=True, status_code=200, json_data=[{
                    "id": "i999111",
                    "type": "Run",
                    "name": "Puente Durante 429",
                    "start_date_local": "2026-12-30T09:00:00",
                    "distance": 5000,
                    "moving_time": 1500,
                }])
            if url.endswith("/wellness"):
                return _mock_resp(ok=True, status_code=200, json_data=[{
                    "id": "2026-12-30",
                    "sleepSecs": 26000,
                    "hrv": 61,
                    "restingHR": 50,
                }])
            return _mock_resp(ok=False, status_code=404, json_data={})

        with patch.dict(os.environ, {"INTERVALS_API_KEY": "env_iv_key_999"}), \
             patch("garmin_client.is_garmin_connected", return_value=True), \
             patch("garmin_client.check_garmin_sync_budget", return_value={"allowed": False, "reason": "rate_limit_429", "retry_after_sec": 480}), \
             patch("device_providers.requests.get", side_effect=_fake_get):
            r_sync = client.get("/api/garmin/sync")
        self.assertEqual(r_sync.status_code, 200)
        body = r_sync.json()
        self.assertEqual(body["status"], "ok")
        self.assertFalse(body["throttled"])
        self.assertIn("intervals_icu", body["provider_sync"])
        self.assertEqual(body["inserted_providers"], 1)


if __name__ == "__main__":
    unittest.main()
