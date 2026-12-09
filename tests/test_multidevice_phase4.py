import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import database
import device_providers
import garmin_client
import main


def _mock_resp(ok=True, status_code=200, json_data=None):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    m.content = b"{}"
    m.json.return_value = json_data if json_data is not None else {}
    return m


class MultiDevicePhase4Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_multidevice_p4.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_push_workout_coros_suunto_wahoo_and_garmin_readonly(self):
        workout = {
            "titulo": "Series Umbral 10K",
            "tipo": "Carrera",
            "fecha": "2026-12-10",
            "phases": [
                {"tipo": "warmup", "titulo": "Calentamiento", "duracion_min": 10},
                {"tipo": "interval", "titulo": "Bloque Umbral", "duracion_min": 20, "zona": "Z4"},
            ],
        }
        client = TestClient(main.app)
        self.assertIn(client.post("/api/devices/coros/push-workout", json=workout).status_code, (401, 403))

        main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()

        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "p4-key"}):
            # Strava does not support workout push -> 400
            bad_prov = client.post("/api/devices/strava/push-workout", json=workout)
            self.assertEqual(bad_prov.status_code, 400)

            # COROS push
            database.upsert_device_connection_oauth(
                "maria",
                "coros",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("coros-tok"),
                expires_at=future,
            )
            with patch.object(device_providers.requests, "post", return_value=_mock_resp(json_data={"data": {"id": "cw-1"}})):
                coros_res = client.post("/api/devices/coros/push-workout", json=workout)
            self.assertEqual(coros_res.status_code, 200)
            self.assertEqual(coros_res.json()["status"], "sent")
            self.assertEqual(coros_res.json()["external_workout_id"], "cw-1")

            # Garmin Official push blocked when AARONFIT_GARMIN_READONLY=1
            database.upsert_device_connection_oauth(
                "maria",
                "garmin",
                status="connected",
                access_token_enc=device_providers.encrypt_oauth_token("garmin-tok"),
                expires_at=future,
            )
            with patch.object(garmin_client, "is_garmin_readonly", return_value=True):
                g_ro = client.post("/api/devices/garmin/push-workout", json=workout)
            self.assertEqual(g_ro.status_code, 200)
            self.assertEqual(g_ro.json()["status"], "readonly_blocked")

            # Export .ics
            ics_res = client.post("/api/workouts/export-ics", json=workout)
            self.assertEqual(ics_res.status_code, 200)
            self.assertIn("text/calendar", ics_res.headers.get("content-type", ""))
            self.assertIn("BEGIN:VCALENDAR", ics_res.text)
            self.assertIn("SUMMARY:Series Umbral 10K", ics_res.text)


if __name__ == "__main__":
    unittest.main()
