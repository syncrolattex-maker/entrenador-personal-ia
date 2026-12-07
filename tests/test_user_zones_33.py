import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import auth
import database
import main


class TestUserZones33(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_zones_33.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-33"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass33!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass33!"})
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

    def test_01_unconfigured_user_uses_safe_estimated_tanaka_and_default_paces(self):
        prof = database.get_athlete_profile("elena")
        self.assertFalse(prof["is_configured"])
        zones = analytics_engine.compute_user_training_zones(prof)
        self.assertEqual(zones["hr_source"], "estimated_tanaka")
        self.assertEqual(zones["hr_method"], "max_hr_pct")
        self.assertEqual(zones["pace_source"], "estimated_default")
        self.assertEqual(len(zones["hr_zones"]), 5)
        self.assertIn("threshold", zones["pace_zones"])
        self.assertEqual(len(zones["power_zones"]), 6)

    def test_02_karvonen_hrr_and_custom_runna_pace_and_power_zones(self):
        prof = database.upsert_athlete_profile(
            "aaron",
            age=43,
            max_hr=182,
            resting_hr=48,
            threshold_pace_sec_km=285.0,
            ftp_w=250.0,
            weekly_days_target=5,
        )
        self.assertTrue(prof["is_configured"])
        zones = analytics_engine.compute_user_training_zones(prof)
        self.assertEqual(zones["hr_source"], "measured")
        self.assertEqual(zones["hr_method"], "karvonen_hrr")
        # Z1 min = 48 + 0.50*(182-48) = 115
        self.assertEqual(zones["hr_zones"][0]["min_bpm"], 115)
        self.assertEqual(zones["pace_source"], "configured")
        self.assertLess(zones["pace_zones"]["interval"]["fast_sec_km"], zones["pace_zones"]["easy"]["fast_sec_km"])
        self.assertEqual(zones["power_zones"][3]["max_w"], 262)  # 1.05 * 250 = 262.5 -> 262

        # Universal load respects personalized hr_cutoffs
        load_custom = analytics_engine.compute_universal_session_load(
            40.0, sport="Carrera", avg_hr=165.0, hr_zone_cutoffs=zones["hr_cutoffs"]
        )
        self.assertEqual(load_custom["load_method"], "trimp_avg_hr")
        self.assertGreater(load_custom["load_score"], 0.0)

    def test_03_multi_user_profile_isolation_and_api_endpoints(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.get("/api/athlete/profile").status_code, 401)
        self.assertEqual(anon.put("/api/athlete/profile", json={"max_hr": 180}).status_code, 401)

        database.upsert_athlete_profile("maria", age=29, max_hr=192, resting_hr=52, threshold_pace_sec_km=250.0)
        r_get = self.client.get("/api/athlete/profile")
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["profile"]["user_id"], "aaron")

        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.csrf_token}
        r_put = self.client.put(
            "/api/athlete/profile",
            json={"max_hr": 180, "resting_hr": 50, "threshold_pace_sec_km": 280.0, "ftp_w": 240.0},
            headers=headers,
        )
        self.assertEqual(r_put.status_code, 200)
        body = r_put.json()
        self.assertEqual(body["profile"]["max_hr"], 180)
        self.assertEqual(body["zones"]["hr_method"], "karvonen_hrr")
        # Maria's profile remains isolated
        self.assertEqual(database.get_athlete_profile("maria")["max_hr"], 192)


if __name__ == "__main__":
    unittest.main()
