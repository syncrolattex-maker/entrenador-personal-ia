import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import database
import main
import plan_config


def _seed_base_weeks(ref_today: date, weekly_km: float, long_km: float, weeks: int = 4, elev_m: float = 0.0, user_id: str = "aaron"):
    monday = ref_today - timedelta(days=ref_today.weekday())
    acts = []
    other_km = round(max(2.0, (weekly_km - long_km) / 2.0), 2)
    for w in range(1, weeks + 1):
        w_mon = monday - timedelta(days=7 * w)
        for idx, (off, km, el) in enumerate([
            (0, other_km, round(elev_m * 0.20)),
            (2, round(max(2.0, weekly_km - long_km - other_km), 2), round(elev_m * 0.30)),
            (5, long_km, round(elev_m * 0.50)),
        ]):
            acts.append({
                "id": f"traj_init_{user_id}_{w}_{idx}",
                "fuente": "Garmin Connect",
                "tipo": "Carrera",
                "nombre": f"Init {w}-{idx}",
                "fecha": f"{(w_mon + timedelta(days=off)).isoformat()}T08:00:00",
                "distancia_km": km,
                "duracion_min": round(km * 6.0, 1),
                "desnivel_m": float(el),
            })
    database.upsert_activities(acts, user_id=user_id)


def _simulate_trajectory(
    discipline: str,
    weeks_to_race: int,
    init_weekly_km: float,
    init_long_km: float,
    init_elev_m: float = 0.0,
    race_elev_m: int = 1200,
    avail_days=None,
):
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    race_date = monday + timedelta(days=7 * (weeks_to_race - 1) + 6)

    if init_weekly_km > 0:
        _seed_base_weeks(today, init_weekly_km, init_long_km, weeks=4, elev_m=init_elev_m)

    cfg = plan_config.validate_and_normalize_goal_config({
        "discipline": discipline,
        "race_date": race_date.isoformat(),
        "elevation_gain_m": race_elev_m if "mtn" in discipline else None,
        "accessible_terrain": ["monte", "cuestas"],
        "available_days": avail_days if avail_days is not None else [0, 1, 2, 3, 4, 5],
        "long_run_day": 5,
        "max_minutes_per_day": 90,
        "goal_bike_km": 0,
        "goal_strength_sessions": 0,
    })

    plans = []
    # Simular semana por semana avanzando la fecha simulada (desplazando actividades hacia atrás cada semana)
    # Para no depender de monkeypatch de date.today(), reconstruimos el historial relativo a `today`
    # avanzando `cfg` y sustituyendo la historia de las semanas previas cumplidas.
    import athlete_state
    from unittest.mock import patch

    for w_idx in range(weeks_to_race):
        sim_today = monday + timedelta(days=7 * w_idx)
        with patch("athlete_state.date") as mock_d:
            mock_d.today.return_value = sim_today
            mock_d.side_effect = lambda *a, **kw: date(*a, **kw)
            mock_d.fromisoformat = date.fromisoformat

            # Patch date.today inside main._construir_plan_semanal via datetime.date? No, main imports date locally.
            # Instead, shift all DB activities back by 7 days after each week and shrink race_date by 7 days!
            pass
    return plans


class TestProgressionTrajectoryInvariants(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_traj.db"
        database._DB_INITIALIZED = False
        database.init_db()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def _run_week_by_week(
        self,
        discipline: str,
        weeks_to_race: int,
        init_weekly_km: float,
        init_long_km: float,
        init_elev_m: float = 0.0,
        race_elev_m: int = 1200,
        avail_days=None,
    ):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        if init_weekly_km > 0:
            _seed_base_weeks(today, init_weekly_km, init_long_km, weeks=4, elev_m=init_elev_m)

        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": discipline,
            "race_date": (monday + timedelta(days=7 * (weeks_to_race - 1) + 6)).isoformat(),
            "elevation_gain_m": race_elev_m if "mtn" in discipline else None,
            "accessible_terrain": ["monte", "cuestas"],
            "available_days": avail_days if avail_days is not None else [0, 1, 2, 3, 4, 5],
            "long_run_day": 5,
            "max_minutes_per_day": 90,
            "goal_bike_km": 0,
            "goal_strength_sessions": 0,
        })

        results = []
        for w_idx in range(weeks_to_race):
            # En cada paso, race_date está a (weeks_to_race - w_idx) semanas desde today
            cfg["race_date"] = (monday + timedelta(days=7 * (weeks_to_race - 1 - w_idx) + 6)).isoformat()
            if w_idx > 0:
                # Simular que ha pasado 1 semana: mover plan_start_date 7 días atrás para no ser semana 1
                cfg["plan_start_date"] = (monday - timedelta(days=7 * w_idx)).isoformat()

            hist = main._load_activities_history_window(days=60, user_id="aaron")
            p = main._construir_plan_semanal(hist, None, goal_cfg=cfg, user_id="aaron")
            cfg = p["goal_config"]
            results.append(p)

            # Verificar invariante de suma de km por sesión == objetivo_km_carrera
            run_days = [d for d in p["dias"] if d["tipo"] in ("Carrera", "Carrera Objetivo")]
            sum_km = round(sum(float(d["distancia_km"]) for d in run_days), 1)
            self.assertAlmostEqual(
                sum_km,
                p["objetivo_km_carrera"],
                delta=0.2,
                msg=f"Sem {w_idx+1}: suma sesiones ({sum_km}) != objetivo ({p['objetivo_km_carrera']})",
            )

            # Desplazar todas las actividades existentes 7 días atrás e insertar las sesiones cumplidas de esta semana en w_off=1
            conn = database._get_conn()
            try:
                cur = conn.cursor()
                cur.execute("SELECT id, start_date FROM activities")
                rows = database._rows_to_dicts(cur, cur.fetchall())
                for r in rows:
                    old_dt = date.fromisoformat(str(r["start_date"])[:10]) - timedelta(days=7)
                    cur.execute("UPDATE activities SET start_date = ? WHERE id = ?", (f"{old_dt.isoformat()}T08:00:00", r["id"]))
                conn.commit()
            finally:
                conn.close()

            new_acts = []
            for idx_d, d in enumerate(run_days):
                # Mapear la fecha de la semana recién generada a w_off=1 (semana recién terminada)
                d_prev = date.fromisoformat(d["fecha"]) - timedelta(days=7)
                new_acts.append({
                    "id": f"sim_{discipline}_w{w_idx}_{idx_d}",
                    "fuente": "Garmin Connect",
                    "tipo": "Carrera",
                    "nombre": d["titulo"],
                    "fecha": f"{d_prev.isoformat()}T08:00:00",
                    "distancia_km": float(d["distancia_km"]),
                    "duracion_min": float(d["duracion_min"]),
                    "desnivel_m": float(d.get("desnivel_objetivo_m") or 0),
                })
            database.upsert_activities(new_acts, user_id="aaron")

        return results

    def test_01_16km_10km_21k_14w_progresses_to_peak_without_week1_deload(self):
        plans = self._run_week_by_week("21k", 14, 16.0, 10.1)
        # Nunca descarga en semana 1
        self.assertFalse(plans[0]["deload_applied"])

        load_kms = [p["objetivo_km_carrera"] for p in plans if not p["deload_applied"]]
        long_kms = [
            max(d["distancia_km"] for d in p["dias"] if d["tipo"] in ("Carrera", "Carrera Objetivo"))
            for p in plans if not p["deload_applied"]
        ]
        self.assertGreaterEqual(max(load_kms), round(16.0 * 1.8, 1))  # >= 28.8 km
        self.assertGreaterEqual(max(long_kms), 14.0)

        # Ninguna semana de carga < semana de carga anterior ni > +10%
        for i in range(1, len(load_kms)):
            self.assertGreaterEqual(load_kms[i], load_kms[i - 1])
            self.assertLessEqual(load_kms[i], round(load_kms[i - 1] * 1.10, 1) + 0.1)

        # Verificar frecuencia como palanca: sube a 5 salidas solo cuando las no-larga promedian >= 3 km y >= 20 min
        self.assertTrue(any(len([d for d in p["dias"] if d["tipo"] == "Carrera"]) == 5 for p in plans))
        # Invariante: ninguna sesión de carrera < 3 km / 20 min salvo trote de activación o calidad corta "Introducción a la intensidad"
        for p in plans:
            for d in p["dias"]:
                if d["tipo"] == "Carrera":
                    is_act = "activación" in d["titulo"].lower()
                    is_short_q = "introducción a la intensidad" in (d.get("detalle") or "").lower()
                    if not (is_act or is_short_q):
                        self.assertGreaterEqual(d["distancia_km"], 3.0, f"Sesión <3km: {d}")
                        self.assertGreaterEqual(d["duracion_min"], 20, f"Sesión <20min: {d}")
        # Si la larga supera el 45% del volumen semanal, el aviso aparece en la sesión y en /plan
        long_w1 = [d for d in plans[0]["dias"] if "tirada" in d["titulo"].lower()][0]
        if long_w1["distancia_km"] / plans[0]["objetivo_km_carrera"] > 0.45:
            self.assertIn(">45 %", long_w1["detalle"])
            self.assertTrue(any(">45 %" in w for w in plans[0]["warnings"]))
        # Semana de carrera: permite 1 trote de activación (20-30 min, >= 3 km) 1-2 días antes
        race_wk_21 = plans[-1]
        self.assertEqual(race_wk_21["phase"], "carrera")
        act_runs_21 = [d for d in race_wk_21["dias"] if d["tipo"] == "Carrera"]
        self.assertGreaterEqual(len(act_runs_21), 1)
        self.assertTrue(all(d["distancia_km"] >= 3.0 and 20 <= d["duracion_min"] <= 30 for d in act_runs_21))

    def test_02_16km_10k_12w_progresses_to_peak_and_12km_long(self):
        plans = self._run_week_by_week("10k", 12, 16.0, 10.1)
        self.assertFalse(plans[0]["deload_applied"])
        load_kms = [p["objetivo_km_carrera"] for p in plans if not p["deload_applied"]]
        long_kms = [
            max(d["distancia_km"] for d in p["dias"] if d["tipo"] in ("Carrera", "Carrera Objetivo"))
            for p in plans if not p["deload_applied"]
        ]
        self.assertGreaterEqual(max(load_kms), round(16.0 * 1.5, 1))  # >= 24.0 km
        self.assertLessEqual(max(load_kms), round(16.0 * 1.8, 1))     # <= 28.8 km (techo 1.8x base baja <20)
        self.assertGreaterEqual(max(long_kms), 12.0)

        # No subir salidas (4->5) en la misma semana en que se sube el volumen
        load_plans = [p for p in plans if not p["deload_applied"]]
        for i in range(1, len(load_plans)):
            prev_runs = len([d for d in load_plans[i - 1]["dias"] if d["tipo"] == "Carrera"])
            curr_runs = len([d for d in load_plans[i]["dias"] if d["tipo"] == "Carrera"])
            if prev_runs == 4 and curr_runs == 5:
                self.assertEqual(load_plans[i]["objetivo_km_carrera"], load_plans[i - 1]["objetivo_km_carrera"])

        # Semana de carrera etiquetada como "carrera", sin tirada larga ficticia ni runs ~1 km
        race_wk = plans[-1]
        self.assertEqual(race_wk["phase"], "carrera")
        pre_runs = [d for d in race_wk["dias"] if d["tipo"] == "Carrera"]
        self.assertTrue(all(d["distancia_km"] >= 3.0 and d["duracion_min"] >= 20 for d in pre_runs))
        self.assertFalse(any("tirada" in d["titulo"].lower() for d in race_wk["dias"]))

        # Verificar reglas de calidad (>=48h antes larga), sin nombre disciplina en rodajes suaves y duración coherente
        p0 = plans[0]
        run_days0 = [d for d in p0["dias"] if d["tipo"] == "Carrera"]
        for rd in run_days0:
            if "rodaje" in rd["titulo"].lower():
                self.assertNotIn("10k", rd["titulo"].lower())
                self.assertNotIn("21k", rd["titulo"].lower())
            self.assertGreater(rd["duracion_min"], 0)
            pace_min_per_km = rd["duracion_min"] / max(0.1, rd["distancia_km"])
            self.assertGreaterEqual(pace_min_per_km, 3.5)
            self.assertLessEqual(pace_min_per_km, 8.5)
        long_idx = next(i for i, d in enumerate(p0["dias"]) if "tirada" in d["titulo"].lower())
        q_idxs = [i for i, d in enumerate(p0["dias"]) if d["tipo"] == "Carrera" and ("progresivos" in d["titulo"].lower() or "intensidad" in d["detalle"].lower() or "progresivo" in d["titulo"].lower() or "series" in d["titulo"].lower() or "ritmo" in d["titulo"].lower() or "umbral" in d["titulo"].lower())]
        if q_idxs:
            dist_days = min(abs(q_idxs[0] - long_idx), 7 - abs(q_idxs[0] - long_idx))
            self.assertGreaterEqual(dist_days, 2)
            # Calidad con < 3 km incluye "Introducción a la intensidad" / progresivos cortos
            q_day = p0["dias"][q_idxs[0]]
            if q_day["distancia_km"] < 3.0:
                self.assertIn("introducción a la intensidad", q_day["detalle"].lower())

    def test_03_40km_16km_strong_runner_not_cut_by_discipline_ceiling(self):
        today = date.today()
        _seed_base_weeks(today, 40.0, 16.0, weeks=4)
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "10k",
            "race_date": (today + timedelta(days=70)).isoformat(),
            "available_days": [0, 1, 2, 3, 4, 5],
            "long_run_day": 5,
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
        self.assertGreaterEqual(p["objetivo_km_carrera"], 40.0)
        long_day = [d for d in p["dias"] if "Tirada" in d["titulo"]][0]
        self.assertGreaterEqual(long_day["distancia_km"], 15.0)

    def test_04_no_history_keeps_3_walk_run_and_viability_warning_on_short_21k(self):
        today = date.today()
        cfg = plan_config.validate_and_normalize_goal_config({
            "discipline": "21k",
            "race_date": (today + timedelta(days=49)).isoformat(),
        })
        p = main._construir_plan_semanal([], None, goal_cfg=cfg, user_id="aaron")
        run_days = [d for d in p["dias"] if d["tipo"] == "Carrera"]
        self.assertEqual(len(run_days), 3)
        self.assertTrue(all("caminar-correr" in d["titulo"].lower() for d in run_days))
        self.assertFalse(p["roadmap"]["viable"])
        self.assertTrue(any("70 %" in w for w in p["warnings"]))

    def test_05_mountain_21k_1200_elevation_grows_with_deload_pattern(self):
        plans = self._run_week_by_week("21k_mtn", 14, 16.0, 10.1, init_elev_m=220.0, race_elev_m=1200)
        self.assertFalse(plans[0]["deload_applied"])
        load_elevs = [p["elevation_gain_target_m"] for p in plans if not p["deload_applied"]]
        deload_elevs = [
            p["elevation_gain_target_m"] for p in plans
            if p["deload_applied"] and p.get("phase") not in ("carrera",) and "taper" not in str(p.get("phase_label") or "").lower()
        ]
        self.assertGreater(load_elevs[-1], load_elevs[0])
        for i in range(1, len(load_elevs)):
            self.assertGreaterEqual(load_elevs[i], load_elevs[i - 1])
            # D+ semanal limitado a +13% sobre la última semana de carga
            self.assertLessEqual(load_elevs[i], round(load_elevs[i - 1] * 1.13) + 2)
        if deload_elevs:
            self.assertLess(deload_elevs[0], max(load_elevs))
        # Unificar % de descarga: en descarga periódica D+ y km bajan al mismo % (~78%)
        for idx_p, p in enumerate(plans):
            if p["deload_applied"] and p.get("phase") == "descarga" and idx_p > 0 and "taper" not in str(p.get("phase_label") or "").lower():
                km_ratio = p["objetivo_km_carrera"] / plans[idx_p - 1]["objetivo_km_carrera"]
                elev_ratio = p["elevation_gain_target_m"] / plans[idx_p - 1]["elevation_gain_target_m"]
                self.assertAlmostEqual(km_ratio, elev_ratio, delta=0.03)
        # Si con +13%/sem no llega al D+ objetivo, avisa en roadmap sin acelerar
        self.assertFalse(plans[0]["roadmap"]["viable"])
        self.assertIn("desnivel insuficiente", (plans[0]["roadmap"].get("viability_warning") or "").lower())
        # Semana de carrera en montaña: fase="carrera", sin tirada larga ficticia ni runs ~1 km
        race_wk = plans[-1]
        self.assertEqual(race_wk["phase"], "carrera")
        pre_runs = [d for d in race_wk["dias"] if d["tipo"] == "Carrera"]
        self.assertTrue(all(d["distancia_km"] >= 3.0 and d["duracion_min"] >= 20 for d in pre_runs))
        # Un solo mensaje de viabilidad de D+ en warnings (sin duplicar 628 vs 845)
        elev_warnings = [w for w in plans[0]["warnings"] if "desnivel insuficiente" in w.lower()]
        self.assertEqual(len(elev_warnings), 1)

    def test_06_roadmap_matches_real_plan_week_by_week(self):
        for disc, wks, ie, re_m in [("21k", 14, 0.0, 0), ("10k", 12, 0.0, 0), ("21k_mtn", 14, 220.0, 1200)]:
            self.tearDown()
            self.setUp()
            plans = self._run_week_by_week(disc, wks, 16.0, 10.1, init_elev_m=ie, race_elev_m=re_m)
            rm_weeks = plans[0]["roadmap"]["weeks"]
            self.assertEqual(len(rm_weeks), len(plans))
            for idx, (rw, pw) in enumerate(zip(rm_weeks, plans)):
                self.assertEqual(rw["phase"], pw["phase"], f"{disc} W{idx+1} phase")
                self.assertEqual(rw["target_km"], pw["objetivo_km_carrera"], f"{disc} W{idx+1} km")
                run_days = [d for d in pw["dias"] if d["tipo"] in ("Carrera", "Carrera Objetivo")]
                self.assertEqual(rw["sessions_count"], len(run_days), f"{disc} W{idx+1} sessions")
                long_days = [d["distancia_km"] for d in run_days if "tirada" in d["titulo"].lower()]
                actual_long = long_days[0] if long_days else 0.0
                self.assertEqual(rw["target_long_km"], actual_long, f"{disc} W{idx+1} long")
                if "mtn" in disc:
                    actual_elev = sum(int(d.get("desnivel_objetivo_m") or 0) for d in run_days)
                    self.assertEqual(rw["target_elev_m"], actual_elev, f"{disc} W{idx+1} elev")


if __name__ == "__main__":
    unittest.main()
