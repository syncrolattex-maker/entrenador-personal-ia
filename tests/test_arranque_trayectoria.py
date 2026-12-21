import re
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import athlete_state
import database
import main
import plan_config


def _seed_real_8w_history(today: date, trailing_zero_weeks: int = 2):
    """
    Reproduce la tabla real de 8 semanas del diagnóstico local:
    w_off 3..10 = [25.4, 24.0, 21.4, 24.2, 15.3, 14.0, 14.0, 21.4] km
    con 3 salidas por semana (~7.6 km no-larga, ~9.6-10.1 km larga) y trailing_zero_weeks a 0 km.
    """
    monday = today - timedelta(days=today.weekday())
    real_weeks = [
        (25.4, 10.1, 3),
        (24.0, 10.0, 3),
        (21.4, 9.6, 3),
        (24.2, 9.8, 3),
        (15.3, 7.3, 2),
        (14.0, 7.0, 2),
        (14.0, 7.0, 2),
        (21.4, 9.4, 3),
    ]
    acts = []
    for idx_w, (wk_km, long_km, n_runs) in enumerate(real_weeks):
        w_off = trailing_zero_weeks + 1 + idx_w
        w_mon = monday - timedelta(days=7 * w_off)
        rem = round(wk_km - long_km, 2)
        if n_runs == 3:
            split = round(rem / 2.0, 2)
            doses = [(0, split), (2, round(rem - split, 2)), (5, long_km)]
        else:
            doses = [(1, rem), (5, long_km)]
        for i, (day_off, km) in enumerate(doses):
            d_str = (w_mon + timedelta(days=day_off)).isoformat()
            acts.append({
                "id": f"real_w{w_off}_{i}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": f"Carrera {w_off}-{i}",
                "fecha": f"{d_str}T08:00:00",
                "distancia_km": km,
                "duracion_min": round(km * 5.65, 1),
                "elevation_gain": 60.0 if i == len(doses) - 1 else 25.0,
                "avg_hr": 148,
            })
    database.upsert_activities(acts, user_id="aaron")
    return acts


class TestArranquePorTrayectoria(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_arranque.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def test_01_nivel_from_trajectory_not_diluted_by_two_zero_weeks(self):
        today = date.today()
        _seed_real_8w_history(today, trailing_zero_weeks=2)
        st = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st["nivel"], "intermedio")
        self.assertEqual(st["base_volumen"]["trailing_zero_weeks"], 2)
        self.assertGreaterEqual(st["base_volumen"]["sustained_peak_km"], 22.0)

    def test_02_variant_a_unconfirmed_2w_gap_uses_last_load_0_9_and_min_session(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        _seed_real_8w_history(today, trailing_zero_weeks=2)

        for disc, wks in [("10k", 12), ("21k", 14), ("21k_mtn", 14)]:
            cfg = plan_config.validate_and_normalize_goal_config({
                "discipline": disc,
                "race_date": (monday + timedelta(days=7 * (wks - 1) + 6)).isoformat(),
                "available_days": [0, 2, 4, 5],
                "long_run_day": 5,
                "elevation_gain_m": 1200 if disc == "21k_mtn" else 0,
                "terrain_access": ["monte"] if disc == "21k_mtn" else [],
            })
            p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
            sp = p["starting_point"]
            self.assertEqual(p["athlete_state"]["nivel"], "intermedio")
            self.assertTrue(sp["unconfirmed_gap"], f"{disc} debe marcar unconfirmed_gap")
            self.assertGreaterEqual(p["objetivo_km_carrera"], 20.0, f"{disc} semana 1 debe ser >= 20 km")
            run_days = [d for d in p["dias"] if d.get("tipo") in ("Carrera", "Carrera Objetivo")]
            self.assertEqual(len(run_days), 3, f"{disc} debe respetar hábito de 3 salidas")
            for d in run_days:
                self.assertGreaterEqual(float(d["distancia_km"]), 4.5, f"{disc} sesión < 4.5 km: {d}")
                m = re.search(r"\((\d+(?:\.\d+)?)\s*km\)", str(d.get("titulo") or ""))
                if m:
                    self.assertAlmostEqual(float(m.group(1)), float(d["distancia_km"]), delta=0.15)
            joined_warn = " ".join(p.get("warnings") or [])
            self.assertIn("He parado", joined_warn)
            self.assertIn("No estaba sincronizado", joined_warn)

    def test_03_variant_b_confirmed_layoff_all_easy_and_no_sub_4_5km(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        _seed_real_8w_history(today, trailing_zero_weeks=2)

        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (monday + timedelta(days=7 * 13 + 6)).isoformat(),
            "available_days": [0, 2, 4, 5],
            "long_run_day": 5,
            "gap_confirmation": "stopped",
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
        sp = p["starting_point"]
        self.assertEqual(p["athlete_state"]["nivel"], "intermedio")
        self.assertFalse(sp["unconfirmed_gap"])
        self.assertGreaterEqual(p["objetivo_km_carrera"], 20.0)
        run_days = [d for d in p["dias"] if d.get("tipo") in ("Carrera", "Carrera Objetivo")]
        self.assertEqual(len(run_days), 3)
        for d in run_days:
            self.assertGreaterEqual(float(d["distancia_km"]), 4.5)
            title_low = str(d.get("titulo") or "").lower()
            self.assertNotIn("series", title_low)
            self.assertNotIn("interval", title_low)
            self.assertNotIn("progresivos cortos (1.5", title_low)

    def test_04_minimum_session_floor_reduces_sessions_instead_of_1_5km(self):
        dist = plan_config.compute_run_session_distribution(
            12.0,
            7.0,
            3,
            easy_pace_sec=340.0,
            typical_non_long_km=7.6,
        )
        # Con suelo ~4.6 km, 5 km restantes solo permiten 1 sesión no larga -> total 2 sesiones
        self.assertEqual(dist["runs_count"], 2)
        self.assertGreaterEqual(dist["rodaje_km"], 4.5)
        self.assertEqual(dist["calidad_km"], 0.0)

    def test_05_no_history_21k_14w_not_viable_and_proposes_alternative(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (monday + timedelta(days=7 * 13 + 6)).isoformat(),
            "available_days": [0, 2, 4, 5],
            "long_run_day": 5,
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
        rm = p["roadmap"]
        self.assertFalse(rm["viable"])
        msg = (rm.get("viability_warning") or "").lower()
        self.assertTrue("objetivo" in msg or "fecha" in msg or "semanas" in msg)


if __name__ == "__main__":
    unittest.main()
