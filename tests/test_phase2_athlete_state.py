import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import athlete_state
import auth
import database
import main
import plan_config


class TestPhase2AthleteState(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_phase2_state.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_01_date_window_counts_all_activities_beyond_limit_30(self):
        today = date.today()
        acts = []
        # 35 recent cycling/strength activities (days 0..17) would push older runs past LIMIT 30
        for i in range(35):
            d_str = (today - timedelta(days=i // 2)).isoformat()
            acts.append({
                "id": f"recent_bike_{i}",
                "fuente": "Garmin Connect",
                "tipo": "Ciclismo" if i % 2 == 0 else "Fuerza",
                "nombre": f"Sesión reciente {i}",
                "fecha": f"{d_str}T09:00:00",
                "distancia_km": 15.0 if i % 2 == 0 else 0.0,
                "duracion_min": 40.0,
            })
        # 10 running sessions placed 24..51 days ago (within 8w window, outside top 30)
        for j in range(10):
            d_str = (today - timedelta(days=24 + j * 3)).isoformat()
            acts.append({
                "id": f"old_run_{j}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": f"Carrera ventana 8s {j}",
                "fecha": f"{d_str}T08:00:00",
                "distancia_km": 8.0,
                "duracion_min": 44.0,
                "desnivel_m": 90.0,
            })
        database.upsert_activities(acts, user_id="aaron")

        st = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertFalse(st["no_history"])
        self.assertEqual(st["base_volumen"]["run_sessions_8w"], 10)
        self.assertEqual(st["base_volumen"]["window_8w_km"], 80.0)
        self.assertEqual(st["base_volumen"]["total_activities_8w"], 45)

    def test_02_beginner_vs_intermediate_vs_fatigued_profiles_differ(self):
        today = date.today()

        # A. Principiante: ~8 km/sem, 2 ses/sem
        beg_acts = [
            {
                "id": f"beg_{i}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje corto",
                "fecha": f"{(today - timedelta(days=2 + i * 4)).isoformat()}T08:00:00",
                "distancia_km": 4.0,
                "duracion_min": 26.0,
                "frecuencia_cardiaca_media": 152,
            }
            for i in range(6)
        ]
        database.upsert_activities(beg_acts, user_id="aaron")
        st_beg = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st_beg["nivel"], "principiante")
        self.assertEqual(st_beg["fatiga"]["estado"], "baja")

        # B. Intermedio: ~25 km/sem, tirada larga 13 km, 3 ses/sem
        int_acts = []
        for w in range(4):
            for idx, (offset, dist) in enumerate([(1, 6.0), (3, 7.0), (5, 13.0)]):
                d_str = (today - timedelta(days=w * 7 + offset)).isoformat()
                int_acts.append({
                    "id": f"int_{w}_{idx}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": "Carrera intermedio",
                    "fecha": f"{d_str}T08:00:00",
                    "distancia_km": dist,
                    "duracion_min": dist * 5.3,
                    "frecuencia_cardiaca_media": 148,
                    "esfuerzo_relativo": 65.0,
                })
        database.upsert_activities(int_acts, user_id="aaron")
        st_int = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st_int["nivel"], "intermedio")
        self.assertGreaterEqual(st_int["base_volumen"]["longest_run_km_8w"], 13.0)

        # C. Fatigado: alta carga aguda reciente + check-in de fatiga y mal sueño
        spike_acts = [
            {
                "id": f"spike_{d}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Carga intensa",
                "fecha": f"{(today - timedelta(days=d)).isoformat()}T08:00:00",
                "distancia_km": 16.0,
                "duracion_min": 85.0,
                "frecuencia_cardiaca_media": 168,
                "esfuerzo_relativo": 220.0,
            }
            for d in range(4)
        ]
        database.upsert_activities(spike_acts, user_id="aaron")
        database.upsert_daily_checkin({
            "date": today.isoformat(),
            "energy": 1,
            "sleep_quality": 2,
            "muscle_fatigue": 5,
            "perceived_stress": 4,
            "physical_discomfort": "Sobrecarga en gemelo",
        })
        st_fat = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st_fat["fatiga"]["estado"], "alta")
        self.assertLess(st_fat["fatiga"]["tsb"], -10.0)
        self.assertTrue(any("fatiga" in p.lower() for p in st_fat["puntos_debiles"]))

    def test_03_threshold_pace_proposed_without_auto_overwriting_and_no_285_default(self):
        today = date.today()
        # No confirmed threshold -> must be None, NEVER 285.0
        st_empty = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertFalse(st_empty["threshold_pace"]["confirmed"])
        self.assertIsNone(st_empty["threshold_pace"]["confirmed_sec"])

        # Seed a 10K official PR (45:00 -> 270.0 s/km)
        database.upsert_official_pr("10K", "10K Valencia", "45:00", today.isoformat())
        st_pr = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertTrue(st_pr["threshold_pace"]["needs_confirmation"])
        self.assertEqual(st_pr["threshold_pace"]["proposal_sec"], 270.0)
        # MUST NOT overwrite app_settings automatically
        self.assertIsNone(database.get_setting("threshold_pace_sec"))

        # Even if user has an older confirmed threshold (295 s/km), propose update without overwriting
        database.set_setting("threshold_pace_sec", "295")
        st_diff = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertTrue(st_diff["threshold_pace"]["confirmed"])
        self.assertEqual(st_diff["threshold_pace"]["confirmed_sec"], 295.0)
        self.assertTrue(st_diff["threshold_pace"]["needs_confirmation"])
        self.assertEqual(st_diff["threshold_pace"]["proposal_sec"], 270.0)
        self.assertEqual(database.get_setting("threshold_pace_sec"), "295")

    def test_04_no_history_rule3_generates_3_walk_run_sessions_zero_elevation_and_questions(self):
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        future_mtn = (date.today() + timedelta(days=120)).isoformat()
        res = client.post(
            "/api/plan/goal",
            json={
                "discipline": "21k_mtn",
                "race_date": future_mtn,
                "elevation_gain_m": 1200,
                "available_days": [0, 1, 2, 3, 4, 5],
                "long_run_day": 5,
            },
        )
        self.assertEqual(res.status_code, 200)
        plan = res.json()["plan"]
        st = plan.get("athlete_state") or {}
        self.assertTrue(st.get("no_history"))
        self.assertEqual(st.get("nivel"), "sin_historial")
        self.assertEqual(st.get("nivel_confianza"), "baja")
        self.assertEqual(plan.get("elevation_gain_target_m"), 0)

        run_days = [d for d in plan["dias"] if d["tipo"] == "Carrera"]
        self.assertEqual(len(run_days), 3)
        for rd in run_days:
            self.assertGreaterEqual(rd["duracion_min"], 20)
            self.assertLessEqual(rd["duracion_min"], 30)
            self.assertIn("caminar-correr", rd["titulo"].lower())
        self.assertTrue(any("carrera" in w.lower() or "historial" in w.lower() for w in plan.get("warnings", [])))

        # Corrección 5: verificar compatibilidad de fases de inicio con Intervals.icu (con objetivo % HR)
        import device_providers
        iv = device_providers.REGISTRY.get("intervals_icu")
        ev = iv._build_intervals_event_payload({
            "local_session_id": run_days[0]["local_session_id"],
            "franja": run_days[0]["franja"],
            "tipo_sesion": run_days[0]["tipo"],
            "fecha": run_days[0]["fecha"],
            "titulo": run_days[0]["titulo"],
            "phases": run_days[0]["phases"],
        })
        self.assertIn("Warmup", ev["description"])
        self.assertIn("Main Set", ev["description"])
        self.assertIn("Cooldown", ev["description"])
        self.assertIn("% HR", ev["description"])

    def test_05_corrections_old_pr_ignored_grade_rejected_stale_checkin_and_bike_only(self):
        today = date.today()
        # 1. Marca de hace 3 años ignorada; marca de hace 8 meses reduce confianza; desnivel alto descartado
        old_3y = (today - timedelta(days=1100)).isoformat()
        recent_8m = (today - timedelta(days=240)).isoformat()
        database.upsert_official_pr("10K", "10K hace 3 años", "40:00", old_3y)
        st_old = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertFalse(st_old["threshold_pace"]["needs_confirmation"])
        self.assertIsNone(st_old["threshold_pace"]["estimated_sec"])

        database.upsert_official_pr("5K", "5K hace 8 meses", "22:00", recent_8m)
        st_8m = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertTrue(st_8m["threshold_pace"]["needs_confirmation"])
        self.assertTrue(st_8m["threshold_pace"]["stale_over_6m"])
        self.assertEqual(st_8m["nivel_confianza"], "baja")

        # 2. Check-in de hace 5 días ignorado (> 3 días)
        stale_chk_date = (today - timedelta(days=5)).isoformat()
        database.upsert_daily_checkin({
            "date": stale_chk_date,
            "energy": 1,
            "muscle_fatigue": 5,
            "perceived_stress": 5,
        })
        st_chk = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertIsNone(st_chk["fatiga"]["latest_checkin_date"])
        self.assertEqual(st_chk["fatiga"]["estado"], "baja")

        # 3. Persona que solo hace bici -> no_running_base=True y plan de inicio caminar-correr para 10K
        bike_only_acts = [
            {
                "id": f"only_bike_{i}",
                "fuente": "Garmin Connect",
                "tipo": "Ciclismo",
                "nombre": "Salida Bici",
                "fecha": f"{(today - timedelta(days=1 + i * 3)).isoformat()}T08:00:00",
                "distancia_km": 40.0,
                "duracion_min": 80.0,
            }
            for i in range(6)
        ]
        database.upsert_activities(bike_only_acts, user_id="aaron")
        st_bike = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertTrue(st_bike["no_running_base"])
        self.assertEqual(st_bike["base_volumen"]["run_sessions_8w"], 0)

        cfg_10k = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today + timedelta(days=80)).isoformat(),
            "available_days": [0, 2, 4, 5],
            "long_run_day": 5,
        })
        p_bike = main._construir_plan_semanal([], None, goal_cfg=cfg_10k)
        run_days = [d for d in p_bike["dias"] if d["tipo"] == "Carrera"]
        self.assertEqual(len(run_days), 3)
        self.assertTrue(all("caminar-correr" in d["titulo"].lower() for d in run_days))

        # 4. Ventana con desnivel negativo / D+ alto descartada para estimar umbral
        steep_date = (today - timedelta(days=4)).isoformat()
        database.upsert_activities([{
            "id": "steep_downhill_run",
            "fuente": "Garmin Connect",
            "tipo": "Carrera",
            "nombre": "Bajada Trail Rápida",
            "fecha": f"{steep_date}T08:00:00",
            "distancia_km": 10.0,
            "duracion_min": 38.0,
            "desnivel_m": 50.0,
            "desnivel_negativo_m": 450.0,
        }], user_id="aaron")
        st_steep = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        # Should NOT estimate ~223s from the downhill run; keeps only valid 5K PR or None
        if st_steep["threshold_pace"]["estimated_sec"] is not None:
            self.assertGreater(st_steep["threshold_pace"]["estimated_sec"], 250.0)

        # 5. Corrección 1: corredor de 8 km/sem con objetivo 10K parte de ~8.6 km/sem, NUNCA 26 km/sem
        low_acts = [
            {
                "id": f"low8_{i}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje 4 km",
                "fecha": f"{(today - timedelta(days=2 + i * 3)).isoformat()}T08:00:00",
                "distancia_km": 4.0,
                "duracion_min": 25.0,
            }
            for i in range(8)
        ]
        # Limpiar actividades previas y sembrar solo las 8 de 4 km -> 8.0 km/sem en 4 sem
        conn = database._get_conn()
        conn.cursor().execute("DELETE FROM activities")
        conn.commit()
        conn.close()
        database.upsert_activities(low_acts, user_id="aaron")
        p_low = main._construir_plan_semanal([], None, goal_cfg=cfg_10k)
        self.assertLessEqual(p_low["objetivo_km_carrera"], 9.5)
        self.assertGreaterEqual(p_low["objetivo_km_carrera"], 8.0)


if __name__ == "__main__":
    unittest.main()
