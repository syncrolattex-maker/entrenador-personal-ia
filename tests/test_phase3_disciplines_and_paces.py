import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import athlete_state
import auth
import database
import device_providers
import main
import plan_config


class TestPhase3DisciplinesAndPaces(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_phase3.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _seed_weekly_km(self, weekly_km: float, weeks: int = 8):
        conn = database._get_conn()
        conn.cursor().execute("DELETE FROM activities")
        conn.commit()
        conn.close()
        today = date.today()
        acts = []
        per_run = round(weekly_km / 2.0, 2)
        for w in range(weeks):
            for idx, offset in enumerate([1, 4]):
                d_str = (today - timedelta(days=w * 7 + offset)).isoformat()
                acts.append({
                    "id": f"run_w{w}_{idx}_{weekly_km}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": f"Rodaje {per_run} km",
                    "fecha": f"{d_str}T08:00:00",
                    "distancia_km": per_run,
                    "duracion_min": round(per_run * 5.8, 1),
                    "desnivel_m": 40.0,
                })
        database.upsert_activities(acts, user_id="aaron")

    def test_01_runner_8km_vs_30km_same_10k_different_plans_no_default_floor(self):
        today = date.today()
        race_dt = (today + timedelta(days=84)).isoformat()
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": race_dt,
            "available_days": [0, 2, 4, 5],
            "long_run_day": 5,
        })

        self._seed_weekly_km(8.0)
        p8 = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertGreaterEqual(p8["objetivo_km_carrera"], 8.0)
        self.assertLessEqual(p8["objetivo_km_carrera"], 9.5)  # Never jumped to 26 km default!

        self._seed_weekly_km(30.0)
        p30 = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertGreaterEqual(p30["objetivo_km_carrera"], 31.0)
        self.assertLessEqual(p30["objetivo_km_carrera"], 35.0)
        self.assertNotEqual(p8["objetivo_km_carrera"], p30["objetivo_km_carrera"])

    def test_02_race_at_6_weeks_vs_16_weeks_phases_deload_and_post_race(self):
        self._seed_weekly_km(20.0)
        today = date.today()

        # 6 semanas para 42K -> fase específica + aviso de preparación insuficiente
        cfg_6w = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=40)).isoformat(),
        })
        p_6w = main._construir_plan_semanal([], None, goal_cfg=cfg_6w)
        self.assertEqual(p_6w["phase"], "especifica")
        self.assertTrue(p_6w["transparency"]["preparacion_insuficiente"])
        self.assertTrue(any("insuficiente" in w.lower() or "mínimo recomendado" in w.lower() for w in p_6w["warnings"]))

        # 16 semanas para 42K -> fase base
        cfg_16w = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=112)).isoformat(),
        })
        p_16w = main._construir_plan_semanal([], None, goal_cfg=cfg_16w)
        self.assertEqual(p_16w["phase"], "base")
        self.assertNotEqual(p_6w["phase"], p_16w["phase"])

        # Ciclo de descarga cada 4 semanas anclado a fecha de carrera (taper_weeks=3 + 4 = 7 sem -> 49 días)
        cfg_deload = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=49)).isoformat(),
        })
        cfg_deload["last_load_week_km"] = 36.0
        p_deload = main._construir_plan_semanal([], None, goal_cfg=cfg_deload)
        self.assertEqual(p_deload["phase"], "descarga")
        self.assertTrue(p_deload["deload_applied"])
        self.assertLess(p_deload["objetivo_km_carrera"], 36.0)
        # Al salir de descarga, last_load_week_km se conservó en 36.0
        self.assertEqual(p_deload["goal_config"]["last_load_week_km"], 36.0)

        # Post-carrera (-3 días)
        cfg_post = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today - timedelta(days=3)).isoformat(),
        })
        p_post = main._construir_plan_semanal([], None, goal_cfg=cfg_post)
        self.assertEqual(p_post["phase"], "post_carrera")
        self.assertTrue(all("series" not in d["titulo"].lower() and "calidad" not in d["titulo"].lower() for d in p_post["dias"]))

    def test_03_same_person_with_and_without_confirmed_threshold_and_coherent_durations(self):
        # 3 salidas/sem (8 + 8 + 12 = 28 km/sem) para que el mínimo por sesión (0.6*8=4.8 km) permita calidad
        today = date.today()
        acts = []
        for w in range(8):
            for idx, (offset, km) in enumerate([(1, 8.0), (3, 8.0), (6, 12.0)]):
                d_str = (today - timedelta(days=w * 7 + offset)).isoformat()
                acts.append({
                    "id": f"thr_w{w}_{idx}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": f"Rodaje {km} km",
                    "fecha": f"{d_str}T08:00:00",
                    "distancia_km": km,
                    "duracion_min": round(km * 5.8, 1),
                    "desnivel_m": 40.0,
                })
        database.upsert_activities(acts, user_id="aaron")
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today + timedelta(days=42)).isoformat(),  # especifica (fuera de ciclo descarga 4s)
            "available_days": [0, 1, 2, 3, 4, 5],
            "max_minutes_per_day": 70,
            "long_run_day": 5,
        })

        # A. Sin umbral confirmado -> 0 target_pace, solo RPE/pulso
        p_no_thr = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertFalse(p_no_thr["transparency"]["forma_detectada"]["umbral_confirmado"])
        for d in p_no_thr["dias"]:
            if d["tipo"] == "Carrera":
                for ph in d.get("phases") or []:
                    self.assertNotIn("target_pace", ph)
                    self.assertIn("RPE", ph.get("target_zone", ""))

        # B. Con umbral confirmado = 300 s/km (5:00 /km) -> multiplicadores exactos y duración coherente
        database.set_setting("threshold_pace_sec", "300")
        p_thr = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertTrue(p_thr["transparency"]["forma_detectada"]["umbral_confirmado"])
        run_days = [d for d in p_thr["dias"] if d["tipo"] == "Carrera"]
        quality_day = [d for d in run_days if "series" in d["titulo"].lower() or "específicas" in d["titulo"].lower()][0]
        work_phases = [ph for ph in quality_day["phases"] if ph["type"] == "WORK"]
        # Series 10K: 0.95-0.98 * 300 = 285-294s = 4:45 - 4:54
        self.assertEqual(work_phases[0]["target_pace"], "4:45 - 4:54")
        # Duración coherente: 4:50/km sobre ~9-10 km está entre 35 y 65 min (no 12 km en 40 min)
        for rd in run_days:
            if rd["distancia_km"] >= 8.0:
                self.assertGreaterEqual(rd["duracion_min"], int(rd["distancia_km"] * 4.5))

    def test_04_3yo_pr_ignored_and_bike_only_person(self):
        today = date.today()
        database.upsert_official_pr("10K", "Marca vieja", "39:30", (today - timedelta(days=1095)).isoformat())
        database.upsert_activities([{
            "id": "bike_only_p3",
            "fuente": "Garmin Connect",
            "tipo": "Ciclismo",
            "nombre": "Ruta Bici",
            "fecha": f"{(today - timedelta(days=2)).isoformat()}T08:00:00",
            "distancia_km": 45.0,
            "duracion_min": 90.0,
        }], user_id="aaron")

        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today + timedelta(days=70)).isoformat(),
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertIsNone(p["athlete_state"]["threshold_pace"]["estimated_sec"])
        run_days = [d for d in p["dias"] if d["tipo"] == "Carrera"]
        self.assertEqual(len(run_days), 3)
        self.assertTrue(all("caminar-correr" in d["titulo"].lower() for d in run_days))

    def test_05_transparency_and_quality_respects_injury(self):
        self._seed_weekly_km(30.0)
        today = date.today()
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=35)).isoformat(),
            "injury_status": "Molestia en rodilla",
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg)
        tr = p["transparency"]
        self.assertIn("forma_detectada", tr)
        self.assertEqual(tr["fase"], "especifica")
        self.assertTrue(bool(tr["cambios_respecto_semana_anterior"]))
        for d in p["dias"]:
            self.assertNotIn("series", d["titulo"].lower())
            self.assertNotIn("umbral", d["titulo"].lower())

    def test_06_periodic_deload_prerequisites_positive_tsb_and_long_run_floor(self):
        today = date.today()
        # A. < 3 semanas de carga reales -> NO aplica descarga periódica (pero SÍ mantiene taper)
        self._seed_weekly_km(24.0, weeks=2)
        cfg_49 = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=49)).isoformat(),
        })
        p_no_hist_deload = main._construir_plan_semanal([], None, goal_cfg=cfg_49)
        self.assertFalse(p_no_hist_deload["deload_applied"])
        self.assertNotEqual(p_no_hist_deload["phase"], "descarga")

        cfg_taper = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=14)).isoformat(),
        })
        p_taper = main._construir_plan_semanal([], None, goal_cfg=cfg_taper)
        self.assertTrue(p_taper["deload_applied"])
        self.assertEqual(p_taper["phase"], "descarga")

        # B. >= 3 semanas de carga + TSB positivo + fecha lejana -> NO aplica descarga periódica
        self._seed_weekly_km(28.0, weeks=6)
        conn = database._get_conn()
        try:
            cur = conn.cursor()
            for i in range(42):
                d_s = (today - timedelta(days=i)).isoformat()
                # Carga alta hace 3-6 semanas y muy baja últimos 7 días -> TSB positivo
                tss = 80.0 if i >= 10 else 10.0
                cur.execute(
                    "INSERT OR REPLACE INTO daily_summaries (date, relative_effort) VALUES (?, ?)",
                    (d_s, tss),
                )
            conn.commit()
        finally:
            conn.close()

        # 42k: taper=3, 11 semanas (77d) -> weeks_before_taper=8 (%4==0) pero lejos y TSB > 0
        cfg_far = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=77)).isoformat(),
        })
        p_far = main._construir_plan_semanal([], None, goal_cfg=cfg_far)
        self.assertGreater(p_far["athlete_state"]["fatiga"]["tsb"], 0.0)
        self.assertFalse(p_far["deload_applied"])

        # C. Descarga periódica válida (TSB <= 0, >= 3 sem carga): recorte 15-25% y larga >= 70% de reciente/carga
        conn = database._get_conn()
        try:
            cur = conn.cursor()
            for i in range(14):
                d_s = (today - timedelta(days=i)).isoformat()
                cur.execute(
                    "INSERT OR REPLACE INTO daily_summaries (date, relative_effort) VALUES (?, ?)",
                    (d_s, 95.0),
                )
            conn.commit()
        finally:
            conn.close()
        cfg_del = plan_config.validate_and_normalize_goal_config({
            "discipline": "42k",
            "race_date": (today + timedelta(days=49)).isoformat(),
        })
        cfg_del["last_load_week_km"] = 36.0
        cfg_del["last_load_long_km"] = 14.0
        p_del = main._construir_plan_semanal([], None, goal_cfg=cfg_del)
        self.assertTrue(p_del["deload_applied"])
        ratio = p_del["objetivo_km_carrera"] / 36.0
        self.assertGreaterEqual(ratio, 0.75)
        self.assertLessEqual(ratio, 0.85)
        long_day = [d for d in p_del["dias"] if "Tirada" in d["titulo"]][0]
        # 70% de 14.0 km = 9.8 km (y nunca < 70% de longest_run_km_8w = 14.0)
        self.assertGreaterEqual(long_day["distancia_km"], round(14.0 * 0.70, 1) - 0.2)
        self.assertLessEqual(long_day["distancia_km"], round(14.0 * 0.80, 1) + 0.2)

    def test_07_long_run_anchored_to_10km_95min_and_consecutive_load_weeks_rules(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        # Semanas w=2,3,4 de carga (>= 2 salidas, >= 70% media 4w), w=1 floja (1 salida de 9 km)
        # y tirada larga reciente de 10 km / 95 min
        acts = []
        for w in (2, 3, 4):
            w_mon = monday - timedelta(days=7 * w)
            acts.append({
                "id": f"lw_{w}_1",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje",
                "fecha": f"{(w_mon + timedelta(days=1)).isoformat()}T08:00:00",
                "distancia_km": 9.0,
                "duracion_min": 55.0,
            })
            acts.append({
                "id": f"lw_{w}_2",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Tirada Larga",
                "fecha": f"{(w_mon + timedelta(days=5)).isoformat()}T08:00:00",
                "distancia_km": 10.0,
                "duracion_min": 95.0,
            })
        # w=1 floja (1 sola salida -> no cuenta como carga, pero no pone a 0 porque w=2,3,4 fueron de carga)
        acts.append({
            "id": "lw_1_weak",
            "fuente": "Garmin Connect",
            "tipo": "Carrera",
            "nombre": "Suave",
            "fecha": f"{(monday - timedelta(days=5)).isoformat()}T08:00:00",
            "distancia_km": 9.0,
            "duracion_min": 55.0,
        })
        database.upsert_activities(acts, user_id="aaron")

        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=70)).isoformat(),
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg)
        self.assertGreaterEqual(p["athlete_state"]["base_volumen"]["consecutive_load_weeks"], 3)
        long_day = [d for d in p["dias"] if "Tirada" in d["titulo"]][0]
        self.assertGreaterEqual(long_day["distancia_km"], 9.0)
        self.assertGreaterEqual(long_day["duracion_min"], 85)

    def test_08_weekly_10pct_cap_overrides_45pct_for_16km_10km_and_40km_14km(self):
        today = date.today()
        # A. Base exacta 16.0 km/sem en ventana de 28 días y larga reciente 10.1 km
        acts_a = []
        for w in range(4):
            d1 = today - timedelta(days=2 + w * 7)
            d2 = today - timedelta(days=6 + w * 7)
            acts_a.append({
                "id": f"a16_{w}_1",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje",
                "fecha": f"{d1.isoformat()}T08:00:00",
                "distancia_km": 5.9,
                "duracion_min": 38.0,
            })
            acts_a.append({
                "id": f"a16_{w}_2",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Larga",
                "fecha": f"{d2.isoformat()}T08:00:00",
                "distancia_km": 10.1,
                "duracion_min": 95.0,
            })
        database.upsert_activities(acts_a, user_id="aaron")
        cfg_a = plan_config.validate_and_normalize_goal_config({"discipline": "mantenimiento"})
        p_a = main._construir_plan_semanal([], None, goal_cfg=cfg_a)
        self.assertGreaterEqual(p_a["objetivo_km_carrera"], 16.0)
        self.assertLessEqual(p_a["objetivo_km_carrera"], 18.0)
        self.assertTrue(any("45 %" in w and "60 %" in w for w in p_a["warnings"]))
        long_a = [d for d in p_a["dias"] if "Tirada" in d["titulo"]][0]
        self.assertLessEqual(long_a["distancia_km"], round(10.1 * 1.10, 1))
        self.assertGreaterEqual(long_a["distancia_km"], 9.0)

        # B. Corredor de 40 km/sem en ventana de 28 días y larga de 14 km -> límite normal del 45 % sigue activo
        conn = database._get_conn()
        conn.cursor().execute("DELETE FROM activities")
        conn.commit()
        conn.close()
        acts_b = []
        for w in range(4):
            for idx, (off, km, mins) in enumerate([(1, 13.0, 75.0), (3, 13.0, 75.0), (6, 14.0, 82.0)]):
                d_b = today - timedelta(days=off + w * 7)
                acts_b.append({
                    "id": f"b40_{w}_{idx}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": "Run",
                    "fecha": f"{d_b.isoformat()}T08:00:00",
                    "distancia_km": km,
                    "duracion_min": mins,
                })
        database.upsert_activities(acts_b, user_id="aaron")
        cfg_b = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=70)).isoformat(),
        })
        p_b = main._construir_plan_semanal([], None, goal_cfg=cfg_b)
        self.assertLessEqual(p_b["objetivo_km_carrera"], round(40.0 * 1.10, 1))
        self.assertFalse(any("relajamos ese tope" in w for w in p_b["warnings"]))
        long_b = [d for d in p_b["dias"] if "Tirada" in d["titulo"]][0]
        self.assertLessEqual(long_b["distancia_km"], round(p_b["objetivo_km_carrera"] * 0.45, 1))

    def test_09_median_long_run_ignores_outlier_lt3_uses_095_and_4_runs_on_4plus_days(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())

        # A. 4 semanas con un pico atípico de 18 km: la mediana de [9.5, 10.0, 10.2, 18.0] = 10.1 km
        acts_4 = []
        for idx, long_km in enumerate([10.0, 10.2, 9.5, 18.0], start=1):
            w_mon = monday - timedelta(days=7 * idx)
            acts_4.append({
                "id": f"med_{idx}_easy",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje",
                "fecha": f"{(w_mon + timedelta(days=1)).isoformat()}T08:00:00",
                "distancia_km": 10.0,
                "duracion_min": 60.0,
            })
            acts_4.append({
                "id": f"med_{idx}_long",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Larga",
                "fecha": f"{(w_mon + timedelta(days=5)).isoformat()}T08:00:00",
                "distancia_km": long_km,
                "duracion_min": long_km * 6.0,
            })
        database.upsert_activities(acts_4, user_id="aaron")
        st_4 = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st_4["base_volumen"]["ref_long_run_km_8w"], 10.1)

        # Con >= 4 días disponibles y salidas no-larga compatibles (>= 3 km) -> 4 salidas de carrera; con 3 días -> 3 salidas
        conn = database._get_conn()
        conn.cursor().execute("DELETE FROM activities")
        conn.commit()
        conn.close()
        acts_freq = []
        for idx in range(1, 5):
            w_mon = monday - timedelta(days=7 * idx)
            for j, (off, km) in enumerate([(0, 6.0), (2, 6.0), (5, 10.1)]):
                acts_freq.append({
                    "id": f"freq_{idx}_{j}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": "Rodaje",
                    "fecha": f"{(w_mon + timedelta(days=off)).isoformat()}T08:00:00",
                    "distancia_km": km,
                    "duracion_min": km * 6.0,
                })
        database.upsert_activities(acts_freq, user_id="aaron")
        cfg_6d = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=70)).isoformat(),
            "available_days": [0, 1, 2, 3, 4, 5],
            "long_run_day": 5,
        })
        p_4runs = main._construir_plan_semanal([], None, goal_cfg=cfg_6d)
        run_days_4 = [d for d in p_4runs["dias"] if d["tipo"] == "Carrera"]
        self.assertEqual(len(run_days_4), 4)
        self.assertLessEqual(
            round(sum(d["distancia_km"] for d in run_days_4), 1),
            p_4runs["objetivo_km_carrera"] + 0.5,
        )

        cfg_3d = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=70)).isoformat(),
            "available_days": [0, 2, 5],
            "long_run_day": 5,
        })
        p_3runs = main._construir_plan_semanal([], None, goal_cfg=cfg_3d)
        self.assertEqual(len([d for d in p_3runs["dias"] if d["tipo"] == "Carrera"]), 3)

        # B. Menos de 3 largas (solo 2 semanas): usa 0.95 x máximo
        conn = database._get_conn()
        conn.cursor().execute("DELETE FROM activities")
        conn.commit()
        conn.close()
        acts_2 = []
        for idx in (1, 2):
            w_mon = monday - timedelta(days=7 * idx)
            acts_2.append({
                "id": f"lt3_{idx}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Larga",
                "fecha": f"{(w_mon + timedelta(days=5)).isoformat()}T08:00:00",
                "distancia_km": 12.0 if idx == 1 else 8.0,
                "duracion_min": 100.0 if idx == 1 else 60.0,
            })
        database.upsert_activities(acts_2, user_id="aaron")
        st_2 = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st_2["base_volumen"]["ref_long_run_km_8w"], 11.4)
        self.assertEqual(st_2["base_volumen"]["ref_long_run_min_8w"], 95.0)

    def test_10_ref_long_run_excludes_current_in_progress_week(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        acts = [
            # Semana en curso (w_off=0): solo un rodaje de 3.6 km
            {
                "id": "cur_wk_easy",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje Hoy",
                "fecha": f"{monday.isoformat()}T08:00:00",
                "distancia_km": 3.6,
                "duracion_min": 23.0,
            }
        ]
        # 3 semanas previas completas (w_off=1,2,3) con largas de 10, 10 y 9 km
        for idx, l_km in enumerate([10.0, 10.0, 9.0], start=1):
            w_mon = monday - timedelta(days=7 * idx)
            acts.append({
                "id": f"prev_l_{idx}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Tirada Larga",
                "fecha": f"{(w_mon + timedelta(days=5)).isoformat()}T08:00:00",
                "distancia_km": l_km,
                "duracion_min": l_km * 6.0,
            })
        database.upsert_activities(acts, user_id="aaron")
        st = athlete_state.compute_athlete_state(user_id="aaron", ref_date=today)
        self.assertEqual(st["base_volumen"]["ref_long_run_km_8w"], 10.0)


if __name__ == "__main__":
    unittest.main()
