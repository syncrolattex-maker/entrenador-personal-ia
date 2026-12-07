import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import database
import main


class GoalsTrendGear6BTests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_goals_6b.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _insert_act(self, eid: str, sport: str, dist_km: float, dur_min: float, start_date: str):
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        cur.execute(
            f"""INSERT INTO activities
                (external_id, name, sport_type, distance_km, duration_min, start_date)
                VALUES ({','.join([p]*6)})""",
            (eid, f"Act {eid}", sport, dist_km, dur_min, start_date),
        )
        conn.commit()
        conn.close()

    def test_upward_trend_sweet_spot_and_gear_alerts(self):
        # ref_date = 2026-07-28 -> W0: 07-22..07-28, W-1: 07-15..07-21
        acts = [
            {"external_id": "1", "sport_type": "running", "distance_km": 20.0, "duration_min": 120, "start_date": "2026-07-18T08:00:00"},
            {"external_id": "2", "sport_type": "running", "distance_km": 21.6, "duration_min": 128, "start_date": "2026-07-25T08:00:00"},
        ]
        goals = [
            {"id": 1, "period": "weekly", "sport_type": "running", "target_km": 20.0, "target_sessions": 1, "label": "20K semanal", "active": 1},
        ]
        report = analytics_engine.evaluate_upward_trend_and_goals(acts, goals=goals, ref_date="2026-07-28")
        self.assertEqual(report["previous_week_km"], 20.0)
        self.assertEqual(report["current_week_km"], 21.6)
        self.assertEqual(report["wow_delta_pct"], 8.0)
        self.assertEqual(report["trend_status"], "sweet_spot")
        self.assertTrue(report["goals"][0]["completed"])

        gear_alerts = analytics_engine.evaluate_gear_wear_alerts([
            {"id": 1, "name": "Pegasus 41", "gear_type": "shoes", "initial_km": 500, "logged_km": 50, "alert_km": 650, "active": 1},
            {"id": 2, "name": "Vaporfly", "gear_type": "shoes", "initial_km": 660, "logged_km": 0, "alert_km": 650, "active": 1},
        ])
        self.assertEqual(gear_alerts[0]["status"], "warning")
        self.assertEqual(gear_alerts[1]["status"], "replace")

    def test_goals_trend_and_gear_endpoints(self):
        self._insert_act("g1", "running", 25.0, 140.0, "2026-07-18T08:00:00")
        self._insert_act("g2", "running", 27.0, 150.0, "2026-07-25T08:00:00")
        database.add_or_update_gear("Nimbus 26", "shoes", "ASICS", initial_km=580.0, alert_km=650.0)

        client = TestClient(main.app)
        self.assertIn(client.get("/api/analytics/upward-trend").status_code, (401, 403))
        self.assertIn(client.get("/api/gear/alerts").status_code, (401, 403))

        main.app.dependency_overrides[main.require_owner_session] = lambda: {"role": "owner"}

        bad_goal = client.post("/api/goals", json={"period": "weekly", "target_km": 0, "target_sessions": 0})
        self.assertEqual(bad_goal.status_code, 400)

        ok_goal = client.post(
            "/api/goals",
            json={"period": "weekly", "sport_type": "running", "target_km": 25.0, "target_sessions": 1, "label": "Base 25K"},
        )
        self.assertEqual(ok_goal.status_code, 200)

        trend_res = client.get("/api/analytics/upward-trend?ref_date=2026-07-28")
        self.assertEqual(trend_res.status_code, 200)
        tr = trend_res.json()["trend"]
        self.assertEqual(tr["trend_status"], "sweet_spot")
        self.assertEqual(tr["wow_delta_pct"], 8.0)
        self.assertEqual(len(tr["goals"]), 1)
        self.assertTrue(tr["goals"][0]["completed"])

        alerts_res = client.get("/api/gear/alerts")
        self.assertEqual(alerts_res.status_code, 200)
        alerts = alerts_res.json()["alerts"]
        nimbus = next((a for a in alerts if a["name"] == "Nimbus 26"), None)
        self.assertIsNotNone(nimbus)
        self.assertEqual(nimbus["status"], "warning")


if __name__ == "__main__":
    unittest.main()
