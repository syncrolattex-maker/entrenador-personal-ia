import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import database
import main
import plan_config
from tests.test_progression_trajectory_invariants import _seed_base_weeks


class TestStartingPointRegression(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_sp_reg.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def test_01_constant_40km_history(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        _seed_base_weeks(today, 40.0, 16.0, weeks=8)
        for disc, wks in [("21k", 14), ("10k", 12)]:
            cfg = plan_config.validate_and_normalize_goal_config({
                "discipline": disc,
                "race_date": (monday + timedelta(days=7 * (wks - 1) + 6)).isoformat(),
                "available_days": [0, 1, 2, 3, 4, 5],
                "long_run_day": 5,
            })
            p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
            self.assertGreaterEqual(p["starting_point"]["sustained_peak_km"], 39.0)
            self.assertGreaterEqual(p["objetivo_km_carrera"], 40.0)
            self.assertFalse(p["starting_point"]["reload_active"])

    def test_02_six_week_layoff_after_strong_history_triggers_controlled_reload(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        # Semanas w_off 7..12 con 34 km/sem sostenidos (pico sostenido = 34.0 km/sem)
        acts = []
        for w_off in range(7, 13):
            w_mon = monday - timedelta(days=7 * w_off)
            for idx, (off, km) in enumerate([(0, 10.0), (2, 10.0), (5, 14.0)]):
                acts.append({
                    "id": f"peak_{w_off}_{idx}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": f"Pico {w_off}-{idx}",
                    "fecha": f"{(w_mon + timedelta(days=off)).isoformat()}T08:00:00",
                    "distancia_km": km,
                    "duracion_min": km * 6.0,
                })
        # Últimas 2 semanas de vuelta suave (~10 km/sem, < 60% de 34 km = 20.4 km)
        for w_off in (1, 2):
            w_mon = monday - timedelta(days=7 * w_off)
            for idx, (off, km) in enumerate([(1, 5.0), (4, 5.0)]):
                acts.append({
                    "id": f"ret_{w_off}_{idx}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": f"Retorno {w_off}-{idx}",
                    "fecha": f"{(w_mon + timedelta(days=off)).isoformat()}T08:00:00",
                    "distancia_km": km,
                    "duracion_min": km * 6.0,
                })
        database.upsert_activities(acts, user_id="aaron")

        for disc, wks in [("21k", 14), ("10k", 12)]:
            cfg = plan_config.validate_and_normalize_goal_config({
                "discipline": disc,
                "race_date": (monday + timedelta(days=7 * (wks - 1) + 6)).isoformat(),
                "available_days": [0, 1, 2, 3, 4, 5],
                "long_run_day": 5,
            })
            p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
            self.assertGreaterEqual(p["starting_point"]["sustained_peak_km"], 32.0)
            self.assertTrue(p["starting_point"]["reload_active"])
            self.assertTrue(any("recarga acelerada controlada" in w.lower() for w in p["warnings"]))
            # Semana 1 crece ~+13% desde el punto de partida (dentro de +12-15%)
            self.assertGreater(p["objetivo_km_carrera"], p["starting_point"]["weekly_km"])
            self.assertAlmostEqual(p["objetivo_km_carrera"], round(p["starting_point"]["weekly_km"] * 1.13, 1), delta=0.2)

    def test_03_no_history_and_manual_override_warning(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        for disc, wks in [("21k", 14), ("10k", 12)]:
            cfg = plan_config.validate_and_normalize_goal_config({
                "discipline": disc,
                "race_date": (monday + timedelta(days=7 * (wks - 1) + 6)).isoformat(),
            })
            p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
            self.assertEqual(p["starting_point"]["history_weeks"], 0)
            self.assertTrue(p["starting_point"]["needs_manual_prompt"])
            self.assertEqual(p["objetivo_km_carrera"], 9.0)

        # Override manual > +40% respecto a historial real avisa claramente y manda
        _seed_base_weeks(today, 12.0, 6.0, weeks=4)
        cfg_ov = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (monday + timedelta(days=7 * 11 + 6)).isoformat(),
            "manual_current_weekly_km": 25.0,
            "manual_current_long_km": 11.0,
        })
        p_ov = main._construir_plan_semanal([], None, goal_cfg=cfg_ov, user_id="aaron")
        self.assertTrue(p_ov["starting_point"]["is_manual_override"])
        self.assertTrue(any("difiere más de un 40 %" in w for w in p_ov["warnings"]))
        self.assertGreaterEqual(p_ov["objetivo_km_carrera"], 24.0)


if __name__ == "__main__":
    unittest.main()
