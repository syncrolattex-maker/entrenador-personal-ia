import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import database
import device_providers
import main


def _mock_resp(ok=True, status_code=200, json_data=None):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    m.json.return_value = json_data if json_data is not None else {}
    return m


class MultiDevicePhase3And5Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_multidevice_p35.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_cross_provider_dedup_prevents_garmin_strava_duplicates(self):
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        cur.execute(
            f"INSERT INTO activities (external_id, source, sport_type, name, distance_km, duration_min, start_date, user_id) VALUES ({','.join([p]*8)})",
            ("garmin_555", "Garmin Connect", "Carrera", "Rodaje Retiro", 10.0, 50.0, "2026-12-08T08:00:00", "aaron"),
        )
        conn.commit()
        conn.close()

        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "p3-key"}):
            database.upsert_device_connection_oauth(
                "aaron",
                "strava",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("strava-tok"),
                external_user_id="9911",
            )
            strava_acts = _mock_resp(
                json_data=[
                    {
                        "id": 888777,
                        "name": "Morning Run",
                        "sport_type": "Run",
                        "start_date_local": "2026-12-08T08:00:35",
                        "distance": 10080.0,
                        "moving_time": 2990,
                        "total_elevation_gain": 30.0,
                        "map": {"summary_polyline": ""},
                    },
                    {
                        "id": 888778,
                        "name": "Evening Ride",
                        "sport_type": "Ride",
                        "start_date_local": "2026-12-08T18:00:00",
                        "distance": 25000.0,
                        "moving_time": 3600,
                        "total_elevation_gain": 180.0,
                        "map": {"summary_polyline": ""},
                    },
                ]
            )
            with patch.object(device_providers.requests, "get", return_value=strava_acts):
                res = device_providers.sync_provider_activities("aaron", "strava")

        self.assertEqual(res["dedup_skipped"], 1)
        self.assertEqual(res["fetched"], 1)
        acts = database.get_activities_paginated(user_id="aaron")["activities"]
        self.assertEqual({a["external_id"] for a in acts}, {"garmin_555", "strava_888778"})

    def test_strava_webhook_verify_and_provider_push_sync(self):
        client = TestClient(main.app)

        with patch.dict(os.environ, {"STRAVA_WEBHOOK_VERIFY_TOKEN": "verify-123", "AARONFIT_TOKEN_ENCRYPTION_KEY": "p3-key"}):
            bad_v = client.get("/api/webhooks/strava?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=abc")
            self.assertEqual(bad_v.status_code, 403)

            ok_v = client.get("/api/webhooks/strava?hub.mode=subscribe&hub.verify_token=verify-123&hub.challenge=xyz99")
            self.assertEqual(ok_v.status_code, 200)
            self.assertEqual(ok_v.json()["hub.challenge"], "xyz99")

            database.upsert_device_connection_oauth(
                "maria",
                "strava",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("m-strava-tok"),
                external_user_id="445566",
            )
            acts_resp = _mock_resp(
                json_data=[
                    {
                        "id": 334455,
                        "name": "Webhook Run",
                        "sport_type": "Run",
                        "start_date_local": "2026-12-09T07:30:00",
                        "distance": 6200.0,
                        "moving_time": 1860,
                        "total_elevation_gain": 25.0,
                        "map": {"summary_polyline": ""},
                    }
                ]
            )
            with patch.object(device_providers.requests, "get", return_value=acts_resp):
                hook = client.post(
                    "/api/webhooks/strava",
                    json={"object_type": "activity", "aspect_type": "create", "owner_id": 445566, "object_id": 334455},
                )
            self.assertEqual(hook.status_code, 200)
            body = hook.json()
            self.assertEqual(body["status"], "processed")
            self.assertEqual(body["sync"]["user_id"], "maria")
            self.assertEqual(body["sync"]["fetched"], 1)

    def test_manual_device_token_connect_and_matrix_reflection(self):
        client = TestClient(main.app)
        self.assertIn(
            client.post("/api/devices/suunto/connect-token", json={"access_token": "tok-123456"}).status_code,
            (401, 403),
        )
        main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"
        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "p5-key"}):
            res = client.post(
                "/api/devices/suunto/connect-token",
                json={"access_token": "suunto-tok-secret", "account_label": "maria_suunto"},
            )
            self.assertEqual(res.status_code, 200)
            matrix = client.get("/api/devices/providers").json()["providers"]
            suunto = next(p for p in matrix if p["provider"] == "suunto")
            self.assertTrue(suunto["connected"])
            self.assertEqual(suunto["account_label"], "maria_suunto")
            raw = database.get_device_connection_oauth("maria", "suunto")
            self.assertEqual(device_providers.decrypt_oauth_token(raw["access_token_enc"]), "suunto-tok-secret")


if __name__ == "__main__":
    unittest.main()
