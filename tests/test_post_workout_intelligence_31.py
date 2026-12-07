import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import ai_coach
import analytics_engine
import auth
import database
import main


class TestPostWorkoutIntelligence31(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_intel_31.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
            "GEMINI_API_KEY": os.environ.get("GEMINI_API_KEY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-31"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass31!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"
        os.environ.pop("GEMINI_API_KEY", None)

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass31!"})
        self.assertEqual(login_res.status_code, 200)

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

    def test_01_insufficient_30d_sample_never_invents_trends(self):
        act = {
            "external_id": "run_new",
            "sport_type": "Carrera",
            "start_date": "2026-12-07",
            "distance_km": 8.0,
            "duration_min": 44.0,
            "elevation_gain": 60.0,
            "avg_hr": 148,
            "relative_effort": 88.0,
        }
        history = [
            {
                "external_id": "run_prev_1",
                "sport_type": "Carrera",
                "start_date": "2026-12-01",
                "distance_km": 6.0,
                "duration_min": 35.0,
                "elevation_gain": 30.0,
                "avg_hr": 145,
                "relative_effort": 60.0,
            }
        ]
        ctx = analytics_engine.build_post_workout_intelligence(act, history)
        self.assertFalse(ctx["sample_sufficient"])
        self.assertEqual(ctx["sample_count_30d"], 1)
        self.assertEqual(ctx["deltas_vs_30d"], {})
        self.assertIn("Muestra insuficiente", ctx["deterministic_summary"])

    def test_02_full_30d_comparison_and_milestone_detection(self):
        act = {
            "external_id": "run_target",
            "sport_type": "Carrera",
            "start_date": "2026-12-07",
            "distance_km": 14.0,
            "duration_min": 66.5,  # 4:45/km
            "elevation_gain": 280.0,
            "avg_hr": 149,
            "relative_effort": 150.0,
        }
        history = [
            {"external_id": "r1", "sport_type": "Carrera", "start_date": "2026-11-20", "distance_km": 8.0, "duration_min": 44.0, "elevation_gain": 80.0, "avg_hr": 150, "relative_effort": 80.0},
            {"external_id": "r2", "sport_type": "Carrera", "start_date": "2026-11-25", "distance_km": 10.0, "duration_min": 55.0, "elevation_gain": 120.0, "avg_hr": 152, "relative_effort": 100.0},
            {"external_id": "r3", "sport_type": "Carrera", "start_date": "2026-12-02", "distance_km": 9.0, "duration_min": 49.5, "elevation_gain": 90.0, "avg_hr": 148, "relative_effort": 90.0},
            # Cycling & >30d activities must be excluded from running 30d window
            {"external_id": "c1", "sport_type": "Ciclismo", "start_date": "2026-12-03", "distance_km": 60.0, "duration_min": 120.0, "elevation_gain": 900.0, "avg_hr": 140, "relative_effort": 200.0},
            {"external_id": "old", "sport_type": "Carrera", "start_date": "2026-10-01", "distance_km": 25.0, "duration_min": 140.0, "elevation_gain": 600.0, "avg_hr": 155, "relative_effort": 280.0},
        ]
        ctx = analytics_engine.build_post_workout_intelligence(act, history)
        self.assertTrue(ctx["sample_sufficient"])
        self.assertEqual(ctx["sample_count_30d"], 3)
        self.assertGreater(ctx["deltas_vs_30d"]["distance_pct"], 50.0)
        self.assertGreater(ctx["deltas_vs_30d"]["load_pct"], 50.0)
        self.assertLess(ctx["deltas_vs_30d"]["pace_delta_sec_km"], -30.0)
        self.assertEqual(len(ctx["milestones"]), 4)

    def test_03_deterministic_fallback_without_gemini(self):
        ctx = analytics_engine.build_post_workout_intelligence(
            {"external_id": "r_det", "sport_type": "Carrera", "start_date": "2026-12-07", "distance_km": 10.0, "duration_min": 50.0, "avg_hr": 150, "relative_effort": 100.0},
            [],
        )
        res = ai_coach.generate_post_workout_intelligence(ctx, use_gemini=True)
        self.assertEqual(res["source_mode"], "deterministic_fallback")
        self.assertTrue(res["headline"])
        self.assertTrue(res["summary"])
        self.assertTrue(res["next_step"])

    def test_04_api_intelligence_endpoint_persists_and_caches_without_clobbering(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.get("/api/activities/run_api_1/intelligence").status_code, 401)

        database.upsert_activities([
            {"id": "run_prev_a", "fecha": "2026-11-28", "tipo": "Carrera", "nombre": "Rodaje 1", "duracion_min": 40, "distancia_km": 7.5, "frecuencia_cardiaca_media": 146},
            {"id": "run_prev_b", "fecha": "2026-12-01", "tipo": "Carrera", "nombre": "Rodaje 2", "duracion_min": 45, "distancia_km": 8.0, "frecuencia_cardiaca_media": 148},
            {"id": "run_prev_c", "fecha": "2026-12-04", "tipo": "Carrera", "nombre": "Rodaje 3", "duracion_min": 42, "distancia_km": 7.8, "frecuencia_cardiaca_media": 147},
            {"id": "run_api_1", "fecha": "2026-12-07", "tipo": "Carrera", "nombre": "Tirada Domingo", "duracion_min": 65, "distancia_km": 13.0, "desnivel_m": 190, "frecuencia_cardiaca_media": 150},
        ])
        database.save_activity_stream("run_api_1", [[39.4, -0.3]], [], [], {}, 190, analysis={"existing_deep_key": "keep_me"})

        r1 = self.client.get("/api/activities/run_api_1/intelligence")
        self.assertEqual(r1.status_code, 200)
        b1 = r1.json()
        self.assertFalse(b1["cached"])
        self.assertTrue(b1["intelligence"]["sample_sufficient"])
        self.assertEqual(b1["intelligence"]["sample_count_30d"], 3)

        # Second call returns cached=True and preserves existing analysis keys
        r2 = self.client.get("/api/activities/run_api_1/intelligence")
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["cached"])

        det = database.get_activity_detail("run_api_1")
        self.assertEqual(det["analysis"]["existing_deep_key"], "keep_me")
        self.assertIn("athlete_intelligence", det["analysis"])


if __name__ == "__main__":
    unittest.main()
