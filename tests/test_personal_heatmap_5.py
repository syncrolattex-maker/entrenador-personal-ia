import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import database
import main


class PersonalHeatmap5Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_heatmap_5.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _insert_act(self, eid: str, name: str, sport: str, start_date: str, dist_km: float, poly):
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        cur.execute(
            f"""INSERT INTO activities
                (external_id, name, sport_type, distance_km, duration_min, avg_hr, elevation_gain, start_date, polyline_json)
                VALUES ({','.join([p]*9)})""",
            (eid, name, sport, dist_km, 45.0, 150, 80.0, start_date, json.dumps(poly)),
        )
        conn.commit()
        conn.close()

    def test_build_personal_heatmap_filters_and_density(self):
        acts = [
            {
                "external_id": "r1",
                "name": "Retiro 1",
                "sport_type": "running",
                "start_date": "2026-06-20T08:00:00",
                "distance_km": 8.0,
                "polyline": [[40.4150, -3.6840], [40.4160, -3.6840], [40.4170, -3.6840]],
            },
            {
                "external_id": "r2",
                "name": "Retiro 2",
                "sport_type": "running",
                "start_date": "2026-01-10T08:00:00",
                "distance_km": 10.0,
                "polyline": [[40.4150, -3.6840], [40.4160, -3.6840], [40.4180, -3.6840]],
            },
            {
                "external_id": "c1",
                "name": "Carril Bici",
                "sport_type": "cycling",
                "start_date": "2026-06-25T09:00:00",
                "distance_km": 32.0,
                "polyline": [[40.5000, -3.7000], [40.5200, -3.7100]],
            },
        ]

        all_hm = analytics_engine.build_personal_heatmap(acts)
        self.assertEqual(all_hm["total_activities"], 3)
        self.assertEqual(all_hm["total_km"], 50.0)
        self.assertIsNotNone(all_hm["bounds"])
        self.assertEqual(all_hm["heat_points"][0][2], 1.0)

        run_90d = analytics_engine.build_personal_heatmap(
            acts, sport_type="running", days=90, ref_date="2026-07-01"
        )
        self.assertEqual(run_90d["total_activities"], 1)
        self.assertEqual(run_90d["total_km"], 8.0)

        empty_swim = analytics_engine.build_personal_heatmap(acts, sport_type="swimming")
        self.assertEqual(empty_swim["total_activities"], 0)
        self.assertEqual(empty_swim["tracks"], [])

    def test_database_and_endpoint_heatmap(self):
        self._insert_act(
            "hm-run-1",
            "Rodaje Casa de Campo",
            "running",
            "2026-06-20T08:00:00",
            9.5,
            [[40.418, -3.745], [40.420, -3.748], [40.422, -3.750]],
        )
        self._insert_act(
            "hm-cyc-1",
            "Ruta Colmenar",
            "cycling",
            "2026-06-22T08:00:00",
            42.0,
            [[40.510, -3.690], [40.560, -3.710]],
        )

        client = TestClient(main.app)
        unauth = client.get("/api/maps/heatmap")
        self.assertIn(unauth.status_code, (401, 403))

        main.app.dependency_overrides[main.require_owner_session] = lambda: {"role": "owner"}

        res_all = client.get("/api/maps/heatmap")
        self.assertEqual(res_all.status_code, 200)
        hm_all = res_all.json()["heatmap"]
        self.assertEqual(hm_all["total_activities"], 2)
        self.assertEqual(hm_all["total_km"], 51.5)
        self.assertEqual(len(hm_all["tracks"]), 2)

        res_run = client.get("/api/maps/heatmap?sport_type=running&days=90&ref_date=2026-07-01")
        self.assertEqual(res_run.status_code, 200)
        hm_run = res_run.json()["heatmap"]
        self.assertEqual(hm_run["total_activities"], 1)
        self.assertEqual(hm_run["tracks"][0]["activity_id"], "hm-run-1")


if __name__ == "__main__":
    unittest.main()
