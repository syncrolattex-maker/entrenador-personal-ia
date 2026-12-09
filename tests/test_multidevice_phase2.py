import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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


class MultiDevicePhase2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_multidevice_p2.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_oauth_callback_and_sync_strava_flow(self):
        client = TestClient(main.app)

        # Unauthenticated sync must be rejected
        self.assertIn(client.post("/api/devices/strava/sync").status_code, (401, 403))

        # Tampered state on callback -> 400
        bad_cb = client.get("/api/devices/strava/callback?code=abc&state=tampered.sig")
        self.assertEqual(bad_cb.status_code, 400)

        env = {
            "AARONFIT_TOKEN_ENCRYPTION_KEY": "p2-test-key",
            "STRAVA_CLIENT_ID": "strava-cid",
            "STRAVA_CLIENT_SECRET": "strava-sec",
        }
        with patch.dict(os.environ, env):
            state_tok = device_providers.create_oauth_state("maria", "strava")
            token_resp = _mock_resp(
                json_data={
                    "access_token": "strava-acc-1",
                    "refresh_token": "strava-ref-1",
                    "expires_in": 3600,
                    "athlete": {"id": 7788, "username": "maria_run"},
                }
            )
            with patch.object(device_providers.requests, "post", return_value=token_resp):
                cb = client.get(
                    f"/api/devices/strava/callback?code=code-123&state={state_tok}&format=json"
                )
            self.assertEqual(cb.status_code, 200)
            self.assertEqual(cb.json()["user_id"], "maria")

            # Now sync as maria via authenticated owner override
            main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"
            acts_resp = _mock_resp(
                json_data=[
                    {
                        "id": 990011,
                        "name": "Morning Retiro",
                        "sport_type": "Run",
                        "start_date_local": "2026-12-08T08:00:00",
                        "distance": 8500.0,
                        "moving_time": 2550,
                        "total_elevation_gain": 45.0,
                        "average_heartrate": 152,
                        "max_heartrate": 171,
                        "map": {"summary_polyline": ""},
                    }
                ]
            )
            with patch.object(device_providers.requests, "get", return_value=acts_resp):
                sync_res = client.post("/api/devices/strava/sync")
            self.assertEqual(sync_res.status_code, 200)
            self.assertEqual(sync_res.json()["fetched"], 1)

            maria_acts = database.get_activities_paginated(user_id="maria")["activities"]
            self.assertEqual(len(maria_acts), 1)
            self.assertEqual(maria_acts[0]["external_id"], "strava_990011")
            # Isolated from aaron
            self.assertEqual(len(database.get_activities_paginated(user_id="aaron")["activities"]), 0)

    def test_auto_refresh_expired_token_and_coros_wahoo_normalization(self):
        env = {
            "AARONFIT_TOKEN_ENCRYPTION_KEY": "p2-test-key",
            "COROS_CLIENT_ID": "coros-cid",
            "COROS_CLIENT_SECRET": "coros-sec",
        }
        with patch.dict(os.environ, env):
            expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            database.upsert_device_connection_oauth(
                "aaron",
                "coros",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("old-coros-tok"),
                refresh_token_enc=device_providers.encrypt_oauth_token("old-coros-ref"),
                expires_at=expired_iso,
            )

            refresh_resp = _mock_resp(
                json_data={
                    "access_token": "fresh-coros-tok",
                    "refresh_token": "fresh-coros-ref",
                    "expires_in": 7200,
                }
            )
            coros_acts = _mock_resp(
                json_data={
                    "data": [
                        {
                            "labelId": "c77",
                            "mode": "run",
                            "name": "COROS Tempo",
                            "startTime": 1796716800,
                            "distance": 10000,
                            "duration": 2700,
                            "ascent": 90,
                            "avgHr": 160,
                        }
                    ]
                }
            )
            with patch.object(device_providers.requests, "post", return_value=refresh_resp), \
                 patch.object(device_providers.requests, "get", return_value=coros_acts):
                res = device_providers.sync_provider_activities("aaron", "coros")
            self.assertEqual(res["fetched"], 1)

            stored = database.get_device_connection_oauth("aaron", "coros")
            self.assertEqual(device_providers.decrypt_oauth_token(stored["access_token_enc"]), "fresh-coros-tok")
            self.assertIsNotNone(stored["last_sync_at"])

            # Wahoo normalization check
            wahoo = device_providers.REGISTRY.get("wahoo")
            w_resp = _mock_resp(
                json_data={
                    "workouts": [
                        {
                            "id": 55,
                            "name": "Wahoo Ride",
                            "workout_type_id": 0,
                            "starts": "2026-12-08T09:00:00Z",
                            "workout_summary": {
                                "distance_accum": 40000,
                                "duration_active_accum": 4800,
                                "ascent_accum": 420,
                                "heart_rate_avg": 145,
                                "power_avg": 215,
                            },
                        }
                    ]
                }
            )
            with patch.object(device_providers.requests, "get", return_value=w_resp):
                w_acts = wahoo.fetch_activities("w-tok")
            self.assertEqual(len(w_acts), 1)
            self.assertEqual(w_acts[0]["tipo"], "Ciclismo")
            self.assertEqual(w_acts[0]["distancia_km"], 40.0)
            self.assertEqual(w_acts[0]["potencia_media_w"], 215.0)


if __name__ == "__main__":
    unittest.main()
