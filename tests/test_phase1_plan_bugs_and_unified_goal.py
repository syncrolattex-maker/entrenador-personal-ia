import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import auth
import database
import main
import plan_config


class TestPhase1PlanBugsAndUnifiedGoal(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_phase1_plan.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_01_discipline_catalog_matches_spec_and_42k_max_long_27(self):
        expected = {
            "10k": (10.0, 8, 35.0, 14.0, None, 1),
            "21k": (21.097, 12, 45.0, 20.0, None, 2),
            "42k": (42.195, 16, 60.0, 27.0, None, 3),
            "10k_mtn": (10.0, 10, 35.0, None, 100, 1),
            "21k_mtn": (21.0, 14, 50.0, None, 180, 2),
            "25k_mtn": (25.0, 16, 55.0, None, 210, 2),
        }
        for disc, vals in expected.items():
            spec = plan_config.DISCIPLINE_CATALOG[disc]
            self.assertEqual(
                (
                    spec["km"],
                    spec["min_weeks"],
                    spec["max_weekly_km"],
                    spec["max_long_km"],
                    spec["max_long_min"],
                    spec["taper_weeks"],
                ),
                vals,
            )

    def test_02_unified_goal_endpoint_validation_and_single_source_of_truth(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        # Missing race_date on race discipline -> HTTP 400
        r_no_date = client.post("/api/plan/goal", json={"discipline": "21k", "race_date": ""})
        self.assertEqual(r_no_date.status_code, 400)

        # Mountain discipline without elevation_gain_m -> HTTP 400
        future_date = (date.today() + timedelta(days=90)).isoformat()
        r_no_gain = client.post(
            "/api/plan/goal",
            json={"discipline": "21k_mtn", "race_date": future_date, "race_name": ""},
        )
        self.assertEqual(r_no_gain.status_code, 400)

        # Optional race_name defaults cleanly and D- stays optional
        r_ok = client.post(
            "/api/plan/goal",
            json={
                "discipline": "21k_mtn",
                "race_date": future_date,
                "race_name": "",
                "elevation_gain_m": 1200,
                "available_days": [0, 1, 3, 5],
                "max_minutes_per_day": 55,
                "long_run_day": 5,
                "accessible_terrain": ["monte", "cuestas"],
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.json()
        self.assertEqual(body["goal"]["discipline"], "21k_mtn")
        self.assertTrue(bool(body["goal"]["race_name"]))
        self.assertEqual(body["goal"]["elevation_gain_m"], 1200)
        self.assertIsNone(body["goal"]["elevation_loss_m"])

        # Reading /api/plan/goal and /api/carrera-objetivo reflect the exact same source
        g_res = client.get("/api/plan/goal").json()
        c_res = client.get("/api/carrera-objetivo").json()
        self.assertEqual(g_res["goal"]["discipline"], "21k_mtn")
        self.assertEqual(c_res["carrera_objetivo"]["elevation_gain_m"], 1200)
        self.assertEqual(c_res["carrera_objetivo"]["fecha"], future_date)

    def test_03_fallo1_changing_discipline_never_carries_previous_km(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        # Start on mantenimiento with manual 16 km
        r1 = client.post(
            "/api/training/goals",
            json={"plan_type": "mantenimiento", "goal_run_km": 16.0, "goal_bike_km": 25.0, "goal_strength_sessions": 2},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["plan"]["objetivo_km_carrera"], 16.0)

        # Switch to 42k via unified goal -> never inherits manual 16 km from mantenimiento
        race_dt = (date.today() + timedelta(days=120)).isoformat()
        r2 = client.post(
            "/api/plan/goal",
            json={"discipline": "42k", "race_date": race_dt, "available_days": [0, 1, 3, 4, 5], "long_run_day": 5},
        )
        self.assertEqual(r2.status_code, 200)
        plan42 = r2.json()["plan"]
        self.assertEqual(plan42["plan_type"], "42k")
        self.assertEqual(plan42["base_objetivo_km_carrera"], 42.0)
        self.assertEqual(plan42["objetivo_km_carrera"], 42.0)
        # 42k long run respects both <= 45% and <= 27.0 km
        long_runs = [d for d in plan42["dias"] if "tirada larga" in d["titulo"].lower()]
        self.assertEqual(len(long_runs), 1)
        self.assertLessEqual(long_runs[0]["distancia_km"], min(27.0, round(42.0 * 0.45, 1)))

        # Also legacy /api/training/goals drops old goal_run_km on discipline change
        r3 = client.post(
            "/api/training/goals",
            json={"plan_type": "21k", "goal_run_km": 16.0, "goal_bike_km": 20.0, "goal_strength_sessions": 1},
        )
        self.assertEqual(r3.status_code, 200)
        self.assertGreaterEqual(r3.json()["plan"]["objetivo_km_carrera"], 34.0)

    def test_04_fallo2_taper_deload_is_idempotent_and_never_stacks(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        taper_date = (date.today() + timedelta(days=5)).isoformat()
        r1 = client.post("/api/plan/goal", json={"discipline": "10k", "race_date": taper_date})
        self.assertEqual(r1.status_code, 200)
        p1 = r1.json()["plan"]
        self.assertTrue(p1["deload_applied"])
        base1 = p1["base_objetivo_km_carrera"]
        eff1 = p1["objetivo_km_carrera"]
        self.assertEqual(eff1, round(base1 * 0.65, 1))

        # Re-saving goal again in taper week must yield the exact same effective km (never 0.65 * 0.65)
        r2 = client.post("/api/plan/goal", json={"discipline": "10k", "race_date": taper_date})
        self.assertEqual(r2.status_code, 200)
        p2 = r2.json()["plan"]
        self.assertEqual(p2["base_objetivo_km_carrera"], base1)
        self.assertEqual(p2["objetivo_km_carrera"], eff1)

    def test_05_fallo4_goal_change_preserves_past_and_completed_days_without_accumulating(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        today = date.today()
        monday = today - timedelta(days=today.weekday())
        days_seed = []
        for i in range(7):
            d_dt = monday + timedelta(days=i)
            d_str = d_dt.isoformat()
            is_past = d_str < today.isoformat()
            days_seed.append({
                "dia": ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"][i],
                "fecha": d_str,
                "es_hoy": d_dt == today,
                "local_session_id": f"weekly:{d_str}:Carrera" if not is_past else f"aaronfit:weekly:{d_str}:s1",
                "tipo": "Carrera" if i in (1, 3, 5) else "Descanso",
                "titulo": f"Sesión Previa {i}",
                "detalle": "Original pre-cambio",
                "opcional": False,
                "duracion_min": 40 if i in (1, 3, 5) else 0,
                "distancia_km": 7.0 if i in (1, 3, 5) else 0.0,
                "zona_objetivo": "Z2",
                "completado": (d_str == today.isoformat() and i == 0) or (is_past and i == 1),
                "estado_dia": "completado" if is_past and i == 1 else "pendiente",
                "estado_label": "Completado" if is_past and i == 1 else "Pendiente",
                "cancelado": False,
            })

        # Ensure today itself is marked completado in DB as a real activity so refresh keeps it completado
        database.upsert_activities([
            {
                "id": "act_today_done",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Carrera Completada Hoy",
                "fecha": f"{today.isoformat()}T08:00:00",
                "distancia_km": 8.0,
                "duracion_min": 42.0,
                "desnivel_m": 50.0,
            }
        ], user_id="aaron")
        if monday < today:
            database.upsert_activities([
                {
                    "id": "act_past_done",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": "Carrera Pasada Completada",
                    "fecha": f"{monday.isoformat()}T08:00:00",
                    "distancia_km": 6.0,
                    "duracion_min": 32.0,
                }
            ], user_id="aaron")
        # Mark today's planned day as Carrera so it matches today's activity
        today_idx = (today - monday).days
        days_seed[today_idx]["tipo"] = "Carrera"
        days_seed[today_idx]["titulo"] = "Hoy Ya Hecho"
        days_seed[today_idx]["completado"] = True

        database.set_setting("locked_weekly_plan", json.dumps({
            "semana_inicio": monday.isoformat(),
            "semana_fin": (monday + timedelta(days=6)).isoformat(),
            "plan_type": "mantenimiento",
            "locked": True,
            "dias": days_seed,
        }))

        # Change goal -> past days and completed today MUST stay preserved; future uncompleted migrate ID
        future_race = (today + timedelta(days=90)).isoformat()
        res = client.post(
            "/api/plan/goal",
            json={
                "discipline": "21k",
                "race_date": future_race,
                "race_name": "21K Nuevo",
                "available_days": [0, 1, 2, 3, 4, 5, 6],
                "long_run_day": 6,
            },
        )
        self.assertEqual(res.status_code, 200)
        new_plan = res.json()["plan"]
        for d in new_plan["dias"]:
            if d["fecha"] < today.isoformat():
                self.assertEqual(d["titulo"], days_seed[(date.fromisoformat(d["fecha"]) - monday).days]["titulo"])
            elif d["fecha"] == today.isoformat():
                self.assertEqual(d["titulo"], "Hoy Ya Hecho")
                self.assertTrue(d["completado"])
            else:
                self.assertTrue(d["local_session_id"].startswith(f"aaronfit:weekly:{d['fecha']}:s1"))

    def test_06_injury_safety_suppresses_quality_and_adds_warning(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        race_dt = (date.today() + timedelta(days=75)).isoformat()
        res = client.post(
            "/api/plan/goal",
            json={
                "discipline": "10k_mtn",
                "race_date": race_dt,
                "elevation_gain_m": 600,
                "injury_status": "Molestia en tendón de Aquiles",
                "available_days": [1, 3, 5],
                "long_run_day": 5,
            },
        )
        self.assertEqual(res.status_code, 200)
        plan = res.json()["plan"]
        self.assertTrue(any("profesional" in w.lower() for w in plan.get("warnings", [])))
        for d in plan["dias"]:
            title_l = d["titulo"].lower()
            self.assertNotIn("intervalo", title_l)
            self.assertNotIn("calidad", title_l)
            self.assertNotIn("cuesta", title_l)
            self.assertNotIn("bajada", title_l)

    def test_07_session_id_migration_and_double_session_franja(self):
        s1, leg = plan_config.normalize_weekly_session_id("weekly:2026-12-15:Carrera", "2026-12-15", "s1")
        s2, leg2 = plan_config.normalize_weekly_session_id("", "2026-12-15", "s2")
        self.assertEqual(s1, "aaronfit:weekly:2026-12-15:s1")
        self.assertEqual(leg, "weekly:2026-12-15:Carrera")
        self.assertEqual(s2, "aaronfit:weekly:2026-12-15:s2")
        self.assertIsNone(leg2)
        self.assertNotEqual(s1, s2)


if __name__ == "__main__":
    unittest.main()
