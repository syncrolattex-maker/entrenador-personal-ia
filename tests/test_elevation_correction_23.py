import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import analytics_engine
import auth
import database
import ingest_engine
import main


SAMPLE_GPX_ELEV = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="NoBarometerPhone" xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <name>Subida Garbi</name>
    <type>running</type>
    <trkseg>
      <trkpt lat="39.6900" lon="-0.3600"><ele>100</ele><time>2026-12-07T09:00:00Z</time></trkpt>
      <trkpt lat="39.6950" lon="-0.3620"><ele>102</ele><time>2026-12-07T09:05:00Z</time></trkpt>
      <trkpt lat="39.7000" lon="-0.3640"><ele>101</ele><time>2026-12-07T09:10:00Z</time></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


class TestElevationCorrection23(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_elev_23.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-23"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass23!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass23!"})
        self.assertEqual(login_res.status_code, 200)
        self.csrf_token = self.client.cookies.get("aaronfit_csrf") or login_res.json().get("csrf_token", "")

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp_dir.cleanup()

    def test_01_hysteresis_ignores_small_gps_vertical_noise(self):
        noisy = [100.0, 101.5, 99.8, 101.2, 100.1]
        res_noise = analytics_engine.compute_elevation_metrics(noisy, hysteresis_m=3.0)
        self.assertEqual(res_noise["elevation_gain"], 0.0)
        self.assertEqual(res_noise["elevation_loss"], 0.0)

        climb = [100.0, 120.0, 145.0, 130.0, 120.0]
        res_climb = analytics_engine.compute_elevation_metrics(climb, hysteresis_m=3.0)
        self.assertEqual(res_climb["elevation_gain"], 45.0)
        self.assertEqual(res_climb["elevation_loss"], 25.0)

    def test_02_correct_elevation_with_dem_interpolates_and_filters(self):
        polyline = [[39.69, -0.36], [39.695, -0.362], [39.70, -0.364]]
        with patch.object(ingest_engine, "fetch_dem_elevations", return_value=[300.0, 410.0, 520.0]):
            res = ingest_engine.correct_elevation_with_dem(polyline, target_length=5)
        self.assertIsNotNone(res)
        self.assertEqual(res["elevation_source"], "dem_corrected")
        self.assertEqual(len(res["elevations_m"]), 5)
        self.assertEqual(res["elevation_gain"], 220.0)
        self.assertEqual(res["elevation_loss"], 0.0)

    def test_03_api_correct_elevation_and_restore_device_roundtrip(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.post("/api/activities/fake/correct-elevation").status_code, 401)

        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.csrf_token}
        b64 = base64.b64encode(SAMPLE_GPX_ELEV).decode("ascii")
        imp = self.client.post("/api/activities/import-file", json={"filename": "garbi.gpx", "content_base64": b64}, headers=headers)
        self.assertEqual(imp.status_code, 200)
        act_id = imp.json()["activity_id"]

        # Network failure returns 502 without corrupting DB
        with patch.object(ingest_engine, "fetch_dem_elevations", return_value=None):
            fail_r = self.client.post(f"/api/activities/{act_id}/correct-elevation", headers=headers)
            self.assertEqual(fail_r.status_code, 502)

        # Successful DEM correction
        with patch.object(ingest_engine, "fetch_dem_elevations", return_value=[300.0, 450.0, 580.0]):
            ok_r = self.client.post(f"/api/activities/{act_id}/correct-elevation", headers=headers)
            self.assertEqual(ok_r.status_code, 200)
            body = ok_r.json()
            self.assertEqual(body["elevation_source"], "dem_corrected")
            self.assertEqual(body["elevation_gain"], 280.0)

        det = self.client.get(f"/api/activities/{act_id}").json()
        self.assertEqual(det["elevation_gain"], 280.0)
        self.assertEqual(det["chart_series"]["elevation_m"], [300.0, 450.0, 580.0])
        self.assertEqual(det["chart_series"]["device_elevation_m"], [100.0, 102.0, 101.0])

        # Restore original device elevation
        rest = self.client.post(f"/api/activities/{act_id}/correct-elevation?restore_device=true", headers=headers)
        self.assertEqual(rest.status_code, 200)
        self.assertEqual(rest.json()["elevation_source"], "device")
        det2 = self.client.get(f"/api/activities/{act_id}").json()
        self.assertEqual(det2["chart_series"]["elevation_m"], [100.0, 102.0, 101.0])


if __name__ == "__main__":
    unittest.main()
