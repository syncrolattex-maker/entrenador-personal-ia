import base64
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import auth
import database
import ingest_engine
import main


def _build_stream_with_stop():
    # 0..600s running at 3.0 m/s (1.8 km), 600..780s stopped (with 1 noisy GPS drift spike), 780..1380s running at 3.0 m/s (1.8 km)
    time_sec = []
    speed_mps = []
    dist_km = []
    cum_m = 0.0
    for t in range(0, 1381, 10):
        time_sec.append(float(t))
        if 600 < t <= 780:
            # 1 single GPS drift spike at t=690
            spd = 0.9 if t == 690 else 0.0
            speed_mps.append(spd)
        else:
            spd = 3.0
            speed_mps.append(spd)
            if t > 0:
                cum_m += spd * 10.0
        dist_km.append(round(cum_m / 1000.0, 3))
    return {"time_sec": time_sec, "speed_mps": speed_mps, "dist_km": dist_km}


GPX_WITH_PAUSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="TestWatch" xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <name>Rodaje con Semaforo</name>
    <type>running</type>
    <trkseg>
      <trkpt lat="39.4700" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:00:00Z</time></trkpt>
      <trkpt lat="39.4727" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:02:00Z</time></trkpt>
      <trkpt lat="39.4754" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:04:00Z</time></trkpt>
      <trkpt lat="39.4754" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:06:00Z</time></trkpt>
      <trkpt lat="39.4754" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:08:00Z</time></trkpt>
      <trkpt lat="39.4754" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:10:00Z</time></trkpt>
      <trkpt lat="39.4781" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:12:00Z</time></trkpt>
      <trkpt lat="39.4808" lon="-0.3760"><ele>10</ele><time>2026-12-07T08:14:00Z</time></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


class TestMovingTime22(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_moving_22.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-22"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass22!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass22!"})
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

    def test_01_running_moving_time_strips_stop_and_rejects_gps_drift(self):
        cs = _build_stream_with_stop()
        res = analytics_engine.compute_moving_time_from_series(cs, sport="Carrera", is_race=False)
        self.assertIsNotNone(res)
        self.assertEqual(res["elapsed_time_sec"], 1380.0)
        self.assertEqual(res["moving_time_sec"], 1200.0)
        self.assertEqual(res["stopped_time_sec"], 180.0)
        self.assertEqual(res["moving_duration_min"], 20.0)
        self.assertEqual(res["elapsed_duration_min"], 23.0)
        self.assertEqual(res["method"], "stream_speed_threshold")
        self.assertIsNotNone(res["avg_moving_pace_str"])

    def test_02_cycling_threshold_vs_running_threshold(self):
        cs = {
            "time_sec": [0.0, 10.0, 20.0, 30.0, 40.0],
            "speed_mps": [0.75, 0.75, 0.75, 0.75, 0.75],
            "dist_km": [0.0, 0.0075, 0.015, 0.0225, 0.03],
        }
        run_res = analytics_engine.compute_moving_time_from_series(cs, sport="Carrera")
        bike_res = analytics_engine.compute_moving_time_from_series(cs, sport="Ciclismo")
        self.assertEqual(run_res["moving_time_sec"], 40.0)
        self.assertEqual(bike_res["moving_time_sec"], 0.0)

    def test_03_race_mode_uses_full_elapsed_time(self):
        cs = _build_stream_with_stop()
        res = analytics_engine.compute_moving_time_from_series(cs, sport="Carrera", is_race=True)
        self.assertEqual(res["moving_time_sec"], 1380.0)
        self.assertEqual(res["stopped_time_sec"], 0.0)
        self.assertEqual(res["method"], "race_elapsed")

    def test_04_gpx_ingestion_automatically_computes_moving_vs_elapsed(self):
        parsed = ingest_engine.parse_activity_file("semaforo.gpx", GPX_WITH_PAUSE)
        act = parsed["activity"]
        self.assertEqual(act["elapsed_duration_min"], 14.0)
        self.assertLess(act["moving_duration_min"], act["elapsed_duration_min"])
        self.assertEqual(act["duracion_min"], act["moving_duration_min"])

    def test_05_recalculate_moving_time_endpoint(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.post("/api/activities/fake/recalculate-moving-time").status_code, 401)

        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.csrf_token}
        b64 = base64.b64encode(GPX_WITH_PAUSE).decode("ascii")
        imp = self.client.post("/api/activities/import-file", json={"filename": "semaforo.gpx", "content_base64": b64}, headers=headers)
        self.assertEqual(imp.status_code, 200)
        act_id = imp.json()["activity_id"]

        # Recalculate as race -> moving_duration_min becomes full 14.0 min
        rec = self.client.post(f"/api/activities/{act_id}/recalculate-moving-time?is_race=true", headers=headers)
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.json()["moving_duration_min"], 14.0)
        self.assertEqual(rec.json()["method"], "race_elapsed")

        det = self.client.get(f"/api/activities/{act_id}")
        self.assertEqual(det.status_code, 200)
        self.assertEqual(det.json()["moving_duration_min"], 14.0)


if __name__ == "__main__":
    unittest.main()
