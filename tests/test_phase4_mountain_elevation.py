import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import database
import main


def _seed_running_history(
    weeks: int = 6,
    weekly_km: float = 28.0,
    weekly_elev_m: float = 400.0,
    this_week_elev_m: float = 0.0,
):
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    acts = []
    for w in range(1, weeks + 1):
        w_mon = monday - timedelta(days=7 * w)
        runs = [
            (w_mon + timedelta(days=1), round(weekly_km * 0.25, 1), round(weekly_elev_m * 0.20)),
            (w_mon + timedelta(days=3), round(weekly_km * 0.30, 1), round(weekly_elev_m * 0.30)),
            (w_mon + timedelta(days=5), round(weekly_km * 0.45, 1), round(weekly_elev_m * 0.50)),
        ]
        for idx, (d, km, elev) in enumerate(runs):
            acts.append({
                "id": f"mtn_run_{w}_{idx}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": f"Trail {w}-{idx}",
                "fecha": f"{d.isoformat()}T08:00:00",
                "distancia_km": km,
                "duracion_min": round(km * 6.5, 1),
                "fc_media": 146,
                "desnivel_m": float(elev),
            })
    if this_week_elev_m > 0:
        acts.append({
            "id": "mtn_this_week_0",
            "fuente": "Garmin Connect",
            "tipo": "Carrera",
            "nombre": "Trail Actual",
            "fecha": f"{monday.isoformat()}T08:00:00",
            "distancia_km": 8.0,
            "duracion_min": 50.0,
            "fc_media": 148,
            "desnivel_m": float(this_week_elev_m),
        })
    database.upsert_activities(acts, user_id="aaron")


class TestPhase4MountainElevation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_p4.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def _base_mtn_cfg(self, days_to_race: int = 35, elev_m: int = 600, terrain=None, injury: bool = False):
        return {
            "discipline": "21k_mtn",
            "race_date": (date.today() + timedelta(days=days_to_race)).isoformat(),
            "race_name": "Trail Test",
            "elevation_gain_m": elev_m,
            "elevation_loss_m": elev_m,
            "available_days": [0, 1, 2, 3, 4, 5],
            "long_run_day": 5,
            "max_minutes_per_day": 90,
            "accessible_terrain": terrain if terrain is not None else ["monte", "cuestas"],
            "has_injury": injury,
            "injury_status": "molestia rodilla" if injury else "",
            "goal_bike_km": 0,
            "goal_strength_sessions": 1,
        }

    def test_01_21k_mtn_600_vs_1400_generates_distinct_plans(self):
        # Con base sólida de D+ (1100 m/sem) y 5 semanas a carrera (fase específica, no descarga)
        _seed_running_history(weeks=6, weekly_km=32.0, weekly_elev_m=1100.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")

        plan_600 = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=35, elev_m=600), user_id="aaron"
        )
        plan_1400 = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=35, elev_m=1400), user_id="aaron"
        )

        self.assertIsNotNone(plan_600["elevation_gain_target_m"])
        self.assertIsNotNone(plan_1400["elevation_gain_target_m"])
        self.assertNotEqual(plan_600["elevation_gain_target_m"], plan_1400["elevation_gain_target_m"])
        self.assertGreater(plan_1400["elevation_gain_target_m"], plan_600["elevation_gain_target_m"])

        long_600 = [d for d in plan_600["dias"] if "Tirada" in d["titulo"]][0]
        long_1400 = [d for d in plan_1400["dias"] if "Tirada" in d["titulo"]][0]
        self.assertGreater(long_1400["desnivel_objetivo_m"], long_600["desnivel_objetivo_m"])

    def test_02_elevation_progression_capped_at_15pct_and_warns_when_base_insufficient(self):
        # Base muy baja de desnivel (150 m/sem) frente a carrera de 1400 m en fase específica
        _seed_running_history(weeks=6, weekly_km=28.0, weekly_elev_m=150.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=35, elev_m=1400), user_id="aaron"
        )
        target_d = plan["elevation_gain_target_m"]
        # Subida máx 10-15% sobre ~150 m
        self.assertLessEqual(target_d, round(150 * 1.15) + 5)
        self.assertTrue(
            any("Base de desnivel insuficiente" in w for w in plan["warnings"]),
            f"Se esperaba aviso de base de D+ insuficiente: {plan['warnings']}",
        )

    def test_03_mountain_never_prescribes_pace_even_with_confirmed_threshold(self):
        _seed_running_history(weeks=6, weekly_km=30.0, weekly_elev_m=500.0)
        database.set_setting("confirmed_threshold_pace_sec", "270")
        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=63, elev_m=900), user_id="aaron"
        )
        run_days = [d for d in plan["dias"] if d["tipo"] == "Carrera"]
        self.assertGreaterEqual(len(run_days), 2)
        for d in run_days:
            self.assertNotIn("/km", d["zona_objetivo"])
            for ph in d.get("phases") or []:
                self.assertNotIn("target_pace", ph, f"Montaña no debe fijar target_pace: {ph}")
        # Fuerza de pierna priorizada en montaña
        str_days = [d for d in plan["dias"] if d["tipo"] == "Fuerza"]
        self.assertTrue(any("Pierna" in d["titulo"] for d in str_days))

    def test_04_no_outdoor_hills_uses_treadmill_stairs_and_warns_about_downhill(self):
        _seed_running_history(weeks=6, weekly_km=28.0, weekly_elev_m=450.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan = main._construir_plan_semanal(
            history,
            None,
            goal_cfg=self._base_mtn_cfg(days_to_race=63, elev_m=900, terrain=["cinta", "escaleras"]),
            user_id="aaron",
        )
        self.assertTrue(
            any("NO sustituyen el entrenamiento de bajada" in w for w in plan["warnings"]),
            f"Debe avisar sobre bajada: {plan['warnings']}",
        )
        run_titles = " ".join(d["titulo"] for d in plan["dias"] if d["tipo"] == "Carrera")
        self.assertTrue("Cinta" in run_titles or "Escaleras" in run_titles)

    def test_05_real_elevation_gain_compared_and_adjusted(self):
        _seed_running_history(weeks=6, weekly_km=28.0, weekly_elev_m=400.0, this_week_elev_m=900.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=63, elev_m=900), user_id="aaron"
        )
        self.assertEqual(plan["week_progress"]["elev_gain_m"], 900)
        self.assertEqual(plan["weekly_compliance"]["elev_pct"], 100)
        self.assertIsNotNone(plan["transparency"]["reajuste_desnivel"])
        self.assertIn("supera el objetivo", plan["transparency"]["reajuste_desnivel"])

    def test_06_injury_or_no_base_suppresses_elevation_and_hills(self):
        _seed_running_history(weeks=6, weekly_km=28.0, weekly_elev_m=500.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan_inj = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=63, elev_m=900, injury=True), user_id="aaron"
        )
        self.assertEqual(plan_inj["elevation_gain_target_m"], 0)
        for d in plan_inj["dias"]:
            self.assertEqual(d.get("desnivel_objetivo_m", 0), 0)
            self.assertNotIn("Cuestas", d["titulo"])
            self.assertNotIn("Bajada", d["titulo"])

    def test_07_same_low_base_600_vs_1400_differs_in_warning_peak_and_session_type_from_base(self):
        # Misma base baja (200 m/sem) en fase BASE (16 semanas = 112 días para 21k_mtn)
        _seed_running_history(weeks=6, weekly_km=26.0, weekly_elev_m=200.0)
        history = main._load_activities_history_window(days=60, user_id="aaron")

        p600 = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=112, elev_m=600), user_id="aaron"
        )
        p1400 = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=112, elev_m=1400), user_id="aaron"
        )

        self.assertEqual(p600["phase"], "base")
        self.assertEqual(p1400["phase"], "base")
        # 1. Aviso desde fase base para 1400 m (200 * 1.13^10 ~ 679 < 1400), no para 600 m (679 >= 600)
        self.assertFalse(any("Base de desnivel insuficiente" in w for w in p600["warnings"]))
        self.assertTrue(any("Base de desnivel insuficiente" in w for w in p1400["warnings"]))
        # 2. Objetivo de pico distinto
        self.assertEqual(p600["transparency"]["pico_desnivel_objetivo_m"], 600)
        self.assertEqual(p1400["transparency"]["pico_desnivel_objetivo_m"], 1400)
        # 3. Tipo de sesión distinto incluso con la misma subida semanal limitada
        titles_600 = " | ".join(d["titulo"] for d in p600["dias"] if d["tipo"] == "Carrera")
        titles_1400 = " | ".join(d["titulo"] for d in p1400["dias"] if d["tipo"] == "Carrera")
        self.assertNotEqual(titles_600, titles_1400)
        self.assertIn("Trail Corrible", titles_600)
        self.assertIn("Alta Montaña", titles_1400)

    def test_08_21k_mtn_long_run_never_below_85min_when_recent_is_95min(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        acts = []
        for w in range(1, 5):
            w_mon = monday - timedelta(days=7 * w)
            acts.append({
                "id": f"mtn95_{w}_1",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje",
                "fecha": f"{(w_mon + timedelta(days=2)).isoformat()}T08:00:00",
                "distancia_km": 6.0,
                "duracion_min": 42.0,
                "desnivel_m": 150.0,
            })
            acts.append({
                "id": f"mtn95_{w}_2",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Larga Trail",
                "fecha": f"{(w_mon + timedelta(days=5)).isoformat()}T08:00:00",
                "distancia_km": 10.0,
                "duracion_min": 95.0,
                "desnivel_m": 300.0,
            })
        database.upsert_activities(acts, user_id="aaron")

        history = main._load_activities_history_window(days=60, user_id="aaron")
        plan = main._construir_plan_semanal(
            history, None, goal_cfg=self._base_mtn_cfg(days_to_race=63, elev_m=1400), user_id="aaron"
        )
        avg_4w = plan["athlete_state"]["base_volumen"]["run_weekly_avg_4w_km"]
        self.assertLessEqual(plan["objetivo_km_carrera"], round(avg_4w * 1.10, 1))
        long_day = [d for d in plan["dias"] if "Tirada" in d["titulo"]][0]
        self.assertGreaterEqual(long_day["duracion_min"], 85)


if __name__ == "__main__":
    unittest.main()
