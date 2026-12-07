import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import database
import main


def _make_track_points(n: int = 8, start_lat: float = 40.4000, lon: float = -3.7000):
    # ~111m per 0.001 deg latitude
    return [[round(start_lat + i * 0.001, 6), lon] for i in range(n)]


class SegmentProgression42Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_seg_42.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _insert_activity(
        self,
        external_id: str,
        name: str,
        start_date: str,
        poly,
        time_sec,
        hr_series,
        elev_series,
        sport_type: str = "running",
    ):
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        dur_min = round(float(time_sec[-1]) / 60.0, 2)
        avg_hr = int(round(sum(hr_series) / len(hr_series)))
        cur.execute(
            f"""INSERT INTO activities
                (external_id, name, sport_type, distance_km, duration_min, avg_hr, elevation_gain, start_date, polyline_json)
                VALUES ({','.join([p]*9)})""",
            (
                external_id,
                name,
                sport_type,
                round((len(poly) - 1) * 0.111, 2),
                dur_min,
                avg_hr,
                round(max(elev_series) - min(elev_series), 1),
                start_date,
                json.dumps(poly),
            ),
        )
        cur.execute(
            f"INSERT INTO activity_streams (activity_id, chart_series_json) VALUES ({p}, {p})",
            (
                external_id,
                json.dumps(
                    {
                        "time_sec": time_sec,
                        "hr": hr_series,
                        "elevation": elev_series,
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

    def test_compute_segment_progression_pr_90d_and_efficiency(self):
        seg = {
            "id": 10,
            "name": "Recta Retiro",
            "sport_type": "running",
            "distance_m": 1000.0,
            "elevation_gain": 20.0,
        }
        efforts = [
            {"id": 1, "activity_id": "a1", "elapsed_sec": 300.0, "avg_hr": 165, "achieved_date": "2026-01-01T08:00:00"},
            {"id": 2, "activity_id": "a2", "elapsed_sec": 280.0, "avg_hr": 160, "achieved_date": "2026-05-15T08:00:00"},
            {"id": 3, "activity_id": "a3", "elapsed_sec": 270.0, "avg_hr": 155, "achieved_date": "2026-06-20T08:00:00"},
        ]
        prog = analytics_engine.compute_segment_progression(seg, efforts, ref_date="2026-07-01")

        self.assertEqual(prog["total_efforts"], 3)
        self.assertEqual(prog["efforts_90d_count"], 2)
        self.assertEqual(prog["local_legend_90d_count"], 2)
        self.assertEqual(prog["best_elapsed_sec"], 270.0)
        self.assertEqual(prog["best_elapsed_str"], "4:30")
        self.assertEqual(prog["delta_vs_pr_sec"], 0.0)
        self.assertEqual(prog["trend_label"], "improving")
        self.assertGreater(prog["efficiency_delta_pct"], 10.0)
        self.assertTrue(prog["history"][0]["is_pr"])
        self.assertTrue(prog["history"][2]["is_best"])

    def test_create_segment_from_activity_and_rescan_history(self):
        poly = _make_track_points(8)
        elev = [100.0, 102.0, 106.0, 112.0, 118.0, 125.0, 126.0, 127.0]

        # Old effort (>90 days before 2026-07-01): 40s per point
        self._insert_activity(
            "act-old",
            "Rodaje Enero",
            "2026-01-10T09:00:00",
            poly,
            [i * 40 for i in range(8)],
            [168] * 8,
            elev,
        )
        # Recent effort 1: 35s per point
        self._insert_activity(
            "act-mid",
            "Rodaje Junio",
            "2026-06-01T09:00:00",
            poly,
            [i * 35 for i in range(8)],
            [162] * 8,
            elev,
        )
        # Recent effort 2 (PR + lower HR): 30s per point
        self._insert_activity(
            "act-new",
            "Series Junio",
            "2026-06-25T09:00:00",
            poly,
            [i * 30 for i in range(8)],
            [154] * 8,
            elev,
        )

        created = database.create_segment_from_activity(
            name="Cuesta Parque",
            activity_id="act-new",
            start_idx=1,
            end_idx=5,
            user_id="aaron",
        )
        self.assertEqual(created["status"], "ok")
        seg_id = created["segment_id"]
        self.assertIsNotNone(seg_id)

        prog = database.get_segment_progression(seg_id, ref_date="2026-07-01")
        self.assertIsNotNone(prog)
        self.assertEqual(prog["total_efforts"], 3)
        self.assertEqual(prog["efforts_90d_count"], 2)
        self.assertEqual(prog["trend_label"], "improving")
        # Slice 1..5 is 4 intervals -> 4*30 = 120s for act-new
        self.assertAlmostEqual(prog["best_elapsed_sec"], 120.0, delta=1.5)

        # Insert a 4th activity later and explicitly rescan
        self._insert_activity(
            "act-latest",
            "Rodaje Julio",
            "2026-07-01T09:00:00",
            poly,
            [i * 28 for i in range(8)],
            [152] * 8,
            elev,
        )
        rescan = database.rescan_segment_efforts(seg_id)
        self.assertEqual(rescan["matched_activities"], 4)
        prog2 = database.get_segment_progression(seg_id, ref_date="2026-07-01")
        self.assertEqual(prog2["total_efforts"], 4)
        self.assertEqual(prog2["efforts_90d_count"], 3)
        self.assertAlmostEqual(prog2["best_elapsed_sec"], 112.0, delta=1.5)

    def test_endpoints_auth_and_from_activity_flow(self):
        poly = _make_track_points(6)
        elev = [50.0, 52.0, 55.0, 60.0, 65.0, 70.0]
        self._insert_activity(
            "act-ep-1",
            "Entreno Test",
            "2026-06-15T08:00:00",
            poly,
            [i * 30 for i in range(6)],
            [158] * 6,
            elev,
        )

        client = TestClient(main.app)

        # Unauthenticated must be rejected
        unauth_post = client.post(
            "/api/segments/from-activity",
            json={"name": "Subida", "activity_id": "act-ep-1", "start_idx": 1, "end_idx": 4},
        )
        self.assertIn(unauth_post.status_code, (401, 403))

        unauth_get = client.get("/api/segments/1/progression")
        self.assertIn(unauth_get.status_code, (401, 403))

        # Authenticated owner flow
        main.app.dependency_overrides[main.require_owner_session] = lambda: {"role": "owner"}

        bad_slice = client.post(
            "/api/segments/from-activity",
            json={"name": "Invalido", "activity_id": "act-ep-1", "start_idx": 4, "end_idx": 2},
        )
        self.assertEqual(bad_slice.status_code, 400)

        ok_post = client.post(
            "/api/segments/from-activity",
            json={"name": "Subida Parque", "activity_id": "act-ep-1", "start_idx": 1, "end_idx": 4},
        )
        self.assertEqual(ok_post.status_code, 200)
        body = ok_post.json()
        self.assertEqual(body["status"], "ok")
        seg_id = body["segment"]["segment_id"]
        self.assertIsNotNone(seg_id)

        ok_prog = client.get(f"/api/segments/{seg_id}/progression?ref_date=2026-07-01")
        self.assertEqual(ok_prog.status_code, 200)
        prog = ok_prog.json()["progression"]
        self.assertEqual(prog["segment_name"], "Subida Parque")
        self.assertEqual(prog["total_efforts"], 1)
        self.assertEqual(prog["efforts_90d_count"], 1)
        self.assertAlmostEqual(prog["best_elapsed_sec"], 90.0, delta=1.5)

        missing_prog = client.get("/api/segments/999999/progression")
        self.assertEqual(missing_prog.status_code, 404)


if __name__ == "__main__":
    unittest.main()
