import copy
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import adaptive_plan
import auth
import database
import main


def _future_week_plan(plan_type="Base"):
    today = date.today()
    days = []
    names = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    specs = [
        ("Descanso", "Descanso", 0, 0.0, "Z1", True),
        ("Carrera", "Series 5x1000m", 50, 9.0, "Z4 Umbral", False),
        ("Carrera", "Rodaje Suave", 40, 7.0, "Z2 Base", False),
        ("Descanso", "Descanso", 0, 0.0, "Z1", False),
        ("Carrera", "Rodaje Aeróbico", 45, 8.0, "Z2 Base", False),
        ("Descanso", "Descanso", 0, 0.0, "Z1", False),
        ("Carrera", "Tirada Larga", 80, 15.0, "Z3-Z4 Progresivo", False),
    ]
    for i, (tipo, titulo, dur, dist, zona, done) in enumerate(specs):
        d_dt = today + timedelta(days=i)
        days.append({
            "dia": names[i % 7],
            "fecha": d_dt.isoformat(),
            "es_hoy": i == 0,
            "tipo": tipo,
            "titulo": titulo,
            "detalle": titulo,
            "opcional": False,
            "duracion_min": dur,
            "distancia_km": dist,
            "zona_objetivo": zona,
            "completado": done,
            "cancelado": False,
        })
    return {
        "semana_inicio": today.isoformat(),
        "semana_fin": (today + timedelta(days=6)).isoformat(),
        "plan_type": plan_type,
        "locked": True,
        "dias": days,
    }


class TestPlanReschedule32(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_resched_32.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-32"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass32!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass32!"})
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

    def test_01_move_workout_to_rest_day_is_immutable_and_updates_slots(self):
        plan = _future_week_plan()
        snapshot = copy.deepcopy(plan)
        src_d = plan["dias"][2]["fecha"]  # Rodaje Suave
        tgt_d = plan["dias"][3]["fecha"]  # Descanso
        out = adaptive_plan.reschedule_weekly_plan(plan, source_date=src_d, action="move", target_date=tgt_d)

        self.assertEqual(plan, snapshot)  # Original never mutated
        new_dias = out["plan"]["dias"]
        self.assertEqual(new_dias[2]["tipo"], "Descanso")
        self.assertEqual(new_dias[3]["titulo"], "Rodaje Suave")
        self.assertEqual(new_dias[3]["fecha"], tgt_d)
        self.assertEqual(out["summary"]["target_date"], tgt_d)

    def test_02_blocks_back_to_back_quality_sessions(self):
        plan = _future_week_plan()
        src_d = plan["dias"][1]["fecha"]  # Series 5x1000m (Z4)
        tgt_d = plan["dias"][5]["fecha"]  # Descanso right before Domingo Tirada Larga (Z3-Z4)
        with self.assertRaises(ValueError):
            adaptive_plan.reschedule_weekly_plan(plan, source_date=src_d, action="move", target_date=tgt_d)

    def test_03_blocks_completed_day_and_taper_last_day_quality_move(self):
        plan = _future_week_plan()
        with self.assertRaises(ValueError):
            adaptive_plan.reschedule_weekly_plan(plan, source_date=plan["dias"][0]["fecha"], action="skip")
        with self.assertRaises(ValueError):
            adaptive_plan.reschedule_weekly_plan(plan, source_date=plan["dias"][2]["fecha"], action="move", target_date=plan["dias"][0]["fecha"])

        taper_plan = _future_week_plan(plan_type="Taper")
        with self.assertRaises(ValueError):
            adaptive_plan.reschedule_weekly_plan(
                taper_plan,
                source_date=taper_plan["dias"][1]["fecha"],
                action="move",
                target_date=taper_plan["dias"][6]["fecha"],
            )

    def test_04_skip_redistributes_in_base_but_not_in_taper(self):
        plan = _future_week_plan(plan_type="Base")
        out = adaptive_plan.reschedule_weekly_plan(plan, source_date=plan["dias"][2]["fecha"], action="skip")
        self.assertTrue(out["plan"]["dias"][2]["cancelado"])
        self.assertEqual(out["summary"]["redistributed_to"], plan["dias"][4]["fecha"])
        self.assertGreater(out["plan"]["dias"][4]["distancia_km"], 8.0)
        self.assertLessEqual(out["plan"]["dias"][4]["distancia_km"], 10.5)

        taper_plan = _future_week_plan(plan_type="Taper")
        out_t = adaptive_plan.reschedule_weekly_plan(taper_plan, source_date=taper_plan["dias"][2]["fecha"], action="skip")
        self.assertIsNone(out_t["summary"]["redistributed_to"])
        self.assertEqual(out_t["plan"]["dias"][4]["distancia_km"], 8.0)

    def test_05_api_reschedule_endpoint(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.post("/api/plan/reschedule", json={"source_date": "2026-12-07", "action": "skip"}).status_code, 401)

        plan = _future_week_plan()
        database.set_setting("locked_weekly_plan", json.dumps(plan))
        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.csrf_token}

        # Invalid back-to-back quality move -> 400
        bad = self.client.post(
            "/api/plan/reschedule",
            json={"source_date": plan["dias"][1]["fecha"], "action": "move", "target_date": plan["dias"][5]["fecha"]},
            headers=headers,
        )
        self.assertEqual(bad.status_code, 400)

        # Valid move -> 200 and persisted
        ok = self.client.post(
            "/api/plan/reschedule",
            json={"source_date": plan["dias"][2]["fecha"], "action": "move", "target_date": plan["dias"][3]["fecha"]},
            headers=headers,
        )
        self.assertEqual(ok.status_code, 200)
        saved = json.loads(database.get_setting("locked_weekly_plan"))
        self.assertEqual(saved["dias"][3]["titulo"], "Rodaje Suave")


if __name__ == "__main__":
    unittest.main()
