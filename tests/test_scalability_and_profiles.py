import json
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
from tests.test_progression_trajectory_invariants import _seed_base_weeks, TestProgressionTrajectoryInvariants


class TestScalabilityAndProfiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_scalability.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def test_01_data_confidence_low_caps_progression_and_warns(self):
        today = date.today()
        # Solo 2 sesiones en 8 semanas -> confianza baja
        database.upsert_activities([
            {
                "id": "low_c1",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje 1",
                "fecha": f"{(today - timedelta(days=10)).isoformat()}T08:00:00",
                "distancia_km": 6.0,
                "duracion_min": 36.0,
            },
            {
                "id": "low_c2",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje 2",
                "fecha": f"{(today - timedelta(days=20)).isoformat()}T08:00:00",
                "distancia_km": 6.0,
                "duracion_min": 36.0,
            },
        ], user_id="user_low")
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today + timedelta(days=70)).isoformat(),
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="user_low")
        self.assertEqual(p["athlete_state"]["data_confidence"], "baja")
        self.assertTrue(any("Confianza de datos baja" in w for w in p["warnings"]))
        # Con confianza baja el crecimiento máximo en roadmap es <= +5%/sem
        wks = [w for w in p["roadmap"]["weeks"] if not w["is_deload"]]
        for i in range(1, len(wks)):
            self.assertLessEqual(wks[i]["target_km"], round(wks[i - 1]["target_km"] * 1.05, 1) + 0.1)

    def test_02_optional_intake_questionnaire_has_lower_weight_than_real_data(self):
        today = date.today()
        _seed_base_weeks(today, 12.0, 6.0, weeks=2, user_id="user_iq")
        database.set_setting(
            "athlete_intake:user_iq",
            json.dumps({
                "habitual_km_sem": 40.0,
                "salidas_sem": 4,
                "tirada_larga_reciente_km": 16.0,
                "anos_corriendo": 3,
            }),
        )
        st = athlete_state.compute_athlete_state(user_id="user_iq", ref_date=today)
        self.assertEqual(st["data_confidence"], "baja")
        self.assertTrue(st["data_confidence_details"]["intake_applied"])
        # Peso menor que datos reales: no salta a 40 km/sem ni siquiera a la mitad de 40 sin base real
        self.assertLess(st["base_volumen"]["run_weekly_avg_4w_km"], 15.0)

    def test_03_sex_and_age_invariant_and_explicit_age_advisories(self):
        today = date.today()
        _seed_base_weeks(today, 22.0, 10.0, weeks=4, user_id="user_male")
        _seed_base_weeks(today, 22.0, 10.0, weeks=4, user_id="user_female")
        race_d = (today + timedelta(days=84)).isoformat()

        cfg_m = plan_config.validate_and_normalize_goal_config({"discipline": "21k", "race_date": race_d, "sex": "M", "age": 35})
        cfg_f = plan_config.validate_and_normalize_goal_config({"discipline": "21k", "race_date": race_d, "sex": "F", "age": 35})
        p_m = main._construir_plan_semanal([], None, goal_cfg=cfg_m, user_id="user_male")
        p_f = main._construir_plan_semanal([], None, goal_cfg=cfg_f, user_id="user_female")
        self.assertEqual(p_m["objetivo_km_carrera"], p_f["objetivo_km_carrera"])
        self.assertEqual(
            [d["distancia_km"] for d in p_m["dias"]],
            [d["distancia_km"] for d in p_f["dias"]],
        )
        self.assertEqual(p_m["roadmap"]["weeks"], p_f["roadmap"]["weeks"])

        # Reglas explícitas de edad (<18 y >=55) añaden aviso sin romper km/progresión
        cfg_u18 = plan_config.validate_and_normalize_goal_config({"discipline": "10k", "race_date": race_d, "age": 16})
        p_u18 = main._construir_plan_semanal([], None, goal_cfg=cfg_u18, user_id="user_male")
        self.assertTrue(any("menor de 18" in w.lower() for w in p_u18["warnings"]))
        cfg_vet = plan_config.validate_and_normalize_goal_config({"discipline": "10k", "race_date": race_d, "age": 60})
        p_vet = main._construir_plan_semanal([], None, goal_cfg=cfg_vet, user_id="user_male")
        self.assertTrue(any("55 años" in w for w in p_vet["warnings"]))

    def test_04_medical_cases_do_not_prescribe_progression_and_warn_doctor(self):
        today = date.today()
        _seed_base_weeks(today, 25.0, 11.0, weeks=4, user_id="user_med")
        for med in ("embarazo", "posparto", "patología cardíaca"):
            cfg = plan_config.validate_and_normalize_goal_config({
                "discipline": "10k",
                "race_date": (today + timedelta(days=70)).isoformat(),
                "medical_condition": med,
            })
            p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="user_med")
            self.assertFalse(p["roadmap"]["viable"])
            self.assertLessEqual(p["objetivo_km_carrera"], 9.0)
            self.assertTrue(any("médico especialista" in w.lower() for w in p["warnings"]))
            self.assertTrue(all("series" not in d["titulo"].lower() for d in p["dias"]))

    def test_05_data_robustness_units_treadmill_trail_dedup_week_start_and_multiuser(self):
        today = date.today()
        d1 = (today - timedelta(days=3)).isoformat()
        d2 = (today - timedelta(days=5)).isoformat()
        # Usuario A: actividad duplicada Garmin + Strava el mismo día, actividad en millas, cinta sin FC/GPS, trail mal clasificado
        database.upsert_activities([
            {
                "id": "g_dup",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Rodaje Garmin",
                "fecha": f"{d1}T08:00:00",
                "distancia_km": 10.0,
                "duracion_min": 55.0,
                "avg_hr": 148,
            },
            {
                "id": "s_dup",
                "fuente": "Strava",
                "tipo": "running",
                "nombre": "Rodaje Strava",
                "fecha": f"{d1}T08:01:00",
                "distancia_km": 10.05,
                "duracion_min": 55.0,
            },
            {
                "id": "tread_mi",
                "fuente": "Garmin Connect",
                "tipo": "treadmill_running",
                "nombre": "Cinta sin GPS ni FC",
                "fecha": f"{d2}T08:00:00",
                "distancia_km": 5.0,
                "unit": "mi",
                "duracion_min": 45.0,
                "has_gps": False,
                "avg_hr": None,
            },
            {
                "id": "trail_mis",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": "Salida montaña",
                "fecha": f"{(today - timedelta(days=9)).isoformat()}T08:00:00",
                "distancia_km": 10.0,
                "duracion_min": 70.0,
                "desnivel_m": 450.0,
            },
        ], user_id="user_a")
        # Usuario B sin actividades: no debe mezclarse con Usuario A
        st_a = athlete_state.compute_athlete_state(user_id="user_a", ref_date=today, week_start_day=6)
        st_b = athlete_state.compute_athlete_state(user_id="user_b", ref_date=today)

        # Deduplicado en BD: 10.0 km (no 20.0) + 5.0 km + 10.0 km = 25.0 km -> 3 sesiones únicas en 4 sem
        self.assertGreaterEqual(st_a["data_confidence_details"]["discarded_count"], 1)
        self.assertEqual(st_a["base_volumen"]["run_sessions_4w"], 3)
        self.assertAlmostEqual(st_a["base_volumen"]["window_4w_km"], 25.0, delta=0.2)
        # Conversión explícita de unidades mi -> km en normalizador
        self.assertAlmostEqual(plan_config.normalize_distance_to_km(5.0, "mi"), 8.05, delta=0.05)
        norm_mi = athlete_state._deduplicate_and_normalize_activities([{
            "start_date": f"{d2}T08:00:00",
            "sport_type": "running",
            "distance_km": 5.0,
            "unit": "mi",
            "duration_min": 45.0,
        }])
        self.assertAlmostEqual(norm_mi["activities"][0]["distance_km"], 8.05, delta=0.05)
        self.assertGreaterEqual(st_a["data_confidence_details"]["no_hr_or_gps_count"], 2)
        self.assertTrue(st_b["no_history"])
        self.assertEqual(st_b["base_volumen"]["window_4w_km"], 0.0)

    def test_06_eight_scalability_profiles_satisfy_invariants(self):
        today = date.today()
        traj = TestProgressionTrajectoryInvariants()
        profiles = [
            ("principiante_sin_historial", 0.0, 0.0, 0.0, None, None),
            ("corredor_16km", 16.0, 10.1, 220.0, None, None),
            ("corredor_constante_40km", 40.0, 16.0, 400.0, None, None),
            ("vuelve_6w_paron_3y_historia", 0.0, 0.0, 0.0, {"habitual_km_sem": 28.0, "tirada_larga_reciente_km": 12.0, "anos_corriendo": 3}, None),
            ("veterano_pocos_km", 12.0, 6.0, 120.0, None, 62),
            ("ciclista_poco_running", 6.0, 4.0, 80.0, None, None),
            ("confianza_baja", 10.0, 5.0, 100.0, None, None),
            ("menor_18", 18.0, 8.0, 150.0, None, 16),
        ]

        for name, wk_km, long_km, elev_m, intake, age in profiles:
            for disc, wks in [("10k", 12), ("21k", 14), ("21k_mtn", 14)]:
                self.tearDown()
                self.setUp()
                if name == "vuelve_6w_paron_3y_historia":
                    # Últimas 6 semanas vacías; semanas 7-8 con carga previa
                    for w_off in (7, 8):
                        d_r = (today - timedelta(days=7 * w_off + 1)).isoformat()
                        database.upsert_activities([{
                            "id": f"ret_{w_off}",
                            "fuente": "Garmin Connect",
                            "tipo": "Carrera",
                            "nombre": "Rodaje previo parón",
                            "fecha": f"{d_r}T08:00:00",
                            "distancia_km": 12.0,
                            "duracion_min": 72.0,
                        }], user_id="aaron")
                    database.set_setting("athlete_intake:aaron", json.dumps(intake))
                elif name == "ciclista_poco_running":
                    _seed_base_weeks(today, wk_km, long_km, weeks=4, elev_m=elev_m)
                    database.upsert_activities([{
                        "id": "bike_1",
                        "fuente": "Garmin Connect",
                        "tipo": "Ciclismo",
                        "nombre": "Ruta Bici",
                        "fecha": f"{(today - timedelta(days=4)).isoformat()}T08:00:00",
                        "distancia_km": 75.0,
                        "duracion_min": 160.0,
                    }], user_id="aaron")
                elif name == "confianza_baja":
                    database.upsert_activities([
                        {
                            "id": "lc_1",
                            "fuente": "Garmin Connect",
                            "tipo": "Carrera",
                            "nombre": "Rodaje suelto 1",
                            "fecha": f"{(today - timedelta(days=8)).isoformat()}T08:00:00",
                            "distancia_km": 5.0,
                            "duracion_min": 30.0,
                        },
                        {
                            "id": "lc_2",
                            "fuente": "Garmin Connect",
                            "tipo": "Carrera",
                            "nombre": "Rodaje suelto 2",
                            "fecha": f"{(today - timedelta(days=25)).isoformat()}T08:00:00",
                            "distancia_km": 5.0,
                            "duracion_min": 30.0,
                        },
                    ], user_id="aaron")
                elif wk_km > 0:
                    _seed_base_weeks(today, wk_km, long_km, weeks=4, elev_m=elev_m)

                monday = today - timedelta(days=today.weekday())
                cfg = plan_config.validate_and_normalize_goal_config({
                    "discipline": disc,
                    "race_date": (monday + timedelta(days=7 * (wks - 1) + 6)).isoformat(),
                    "elevation_gain_m": 1200 if "mtn" in disc else None,
                    "accessible_terrain": ["monte", "cuestas"],
                    "available_days": [0, 1, 2, 3, 4, 5],
                    "long_run_day": 5,
                    "age": age,
                })
                p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
                self.assertIn("roadmap", p)
                self.assertTrue(len(p["roadmap"]["weeks"]) == wks)
                # Invariante: suma exacta = objetivo semanal
                run_days = [d for d in p["dias"] if d["tipo"] in ("Carrera", "Carrera Objetivo")]
                self.assertAlmostEqual(
                    sum(float(d["distancia_km"]) for d in run_days),
                    float(p["objetivo_km_carrera"]),
                    delta=0.2,
                    msg=f"{name}/{disc}",
                )
                # Invariante: calidad >= 48h antes de la tirada larga
                long_idxs = [i for i, d in enumerate(p["dias"]) if "tirada" in d["titulo"].lower()]
                q_idxs = [
                    i for i, d in enumerate(p["dias"])
                    if d["tipo"] == "Carrera" and any(k in d["titulo"].lower() for k in ("series", "umbral", "tempo", "cuestas", "subidas", "simulación"))
                ]
                if long_idxs and q_idxs:
                    dist_d = min(abs(q_idxs[0] - long_idxs[0]), 7 - abs(q_idxs[0] - long_idxs[0]))
                    self.assertGreaterEqual(dist_d, 2, f"{name}/{disc}")
                # Invariante roadmap: ninguna semana de carga supera +10%
                rm_loads = [w for w in p["roadmap"]["weeks"] if not w["is_deload"]]
                for i in range(1, len(rm_loads)):
                    self.assertLessEqual(
                        rm_loads[i]["target_km"],
                        round(rm_loads[i - 1]["target_km"] * 1.10, 1) + 0.1,
                        f"{name}/{disc}",
                    )


if __name__ == "__main__":
    unittest.main()
