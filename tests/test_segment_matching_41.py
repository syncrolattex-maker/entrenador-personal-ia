import json
import tempfile
import unittest
from pathlib import Path

import analytics_engine
import database


def _straight_segment():
    # ~1 km north along lon=-0.3700 from lat 39.4700 to 39.4790
    path = [[39.4700 + i * 0.001, -0.3700] for i in range(10)]
    return {
        "id": 1,
        "name": "Recta Turia 1K",
        "sport_type": "Carrera",
        "start_lat": path[0][0],
        "start_lon": path[0][1],
        "end_lat": path[-1][0],
        "end_lon": path[-1][1],
        "distance_m": 1000.0,
        "elevation_gain": 25.0,
        "path_polyline": path,
    }


class TestSegmentMatching41(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_seg_41.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_01_valid_forward_match_computes_time_hr_and_vam(self):
        seg = _straight_segment()
        # Lead-in + segment + cool-down
        poly = [[39.4680, -0.3700], [39.4690, -0.3700]] + seg["path_polyline"] + [[39.4800, -0.3700]]
        times = [i * 30.0 for i in range(len(poly))]
        hrs = [130, 135] + [162] * 10 + [140]
        m = analytics_engine.match_segment_to_track(seg, poly, time_sec=times, hr_series=hrs)
        self.assertIsNotNone(m)
        self.assertEqual(m["start_idx"], 2)
        self.assertEqual(m["end_idx"], 11)
        self.assertAlmostEqual(m["elapsed_sec"], 270.0, delta=5.0)
        self.assertEqual(m["avg_hr"], 162)
        self.assertGreater(m["vam_mh"], 300)

    def test_02_rejects_detour_with_excessive_distance(self):
        seg = _straight_segment()
        # Same start & end, but huge loop out to lon=-0.3500 (>2x distance)
        poly = [
            [39.4700, -0.3700],
            [39.4740, -0.3500],
            [39.4760, -0.3500],
            [39.4790, -0.3700],
        ]
        times = [0.0, 200.0, 400.0, 600.0]
        m = analytics_engine.match_segment_to_track(seg, poly, time_sec=times)
        self.assertIsNone(m)

    def test_03_rejects_parallel_street_violating_corridor(self):
        seg = _straight_segment()
        # Same start & end, similar total distance, but shifted ~170m east (lon=-0.3680) in the middle
        poly = (
            [[39.4700, -0.3700]]
            + [[39.4700 + i * 0.001, -0.3680] for i in range(1, 9)]
            + [[39.4790, -0.3700]]
        )
        times = [i * 30.0 for i in range(len(poly))]
        m = analytics_engine.match_segment_to_track(seg, poly, time_sec=times)
        self.assertIsNone(m)

    def test_04_rejects_reverse_direction(self):
        seg = _straight_segment()
        poly_rev = list(reversed(seg["path_polyline"]))
        times = [i * 30.0 for i in range(len(poly_rev))]
        m = analytics_engine.match_segment_to_track(seg, poly_rev, time_sec=times)
        self.assertIsNone(m)

    def test_05_database_upsert_uses_geometric_matcher(self):
        seg = _straight_segment()
        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO segments (name, sport_type, start_lat, start_lon, end_lat, end_lon, distance_m, elevation_gain, path_polyline_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (seg["name"], seg["sport_type"], seg["start_lat"], seg["start_lon"], seg["end_lat"], seg["end_lon"], seg["distance_m"], seg["elevation_gain"], json.dumps(seg["path_polyline"])),
        )
        conn.commit()
        conn.close()

        # Valid activity -> 1 effort inserted
        database.upsert_activities([{
            "id": "seg_valid_1",
            "fecha": "2026-12-07",
            "tipo": "Carrera",
            "nombre": "Test Segmento OK",
            "duracion_min": 5.0,
            "distancia_km": 1.0,
            "frecuencia_cardiaca_media": 160,
            "polyline": seg["path_polyline"],
        }])
        # False-positive parallel street -> 0 efforts inserted
        parallel = [[39.4700, -0.3700]] + [[39.4700 + i * 0.001, -0.3680] for i in range(1, 9)] + [[39.4790, -0.3700]]
        database.upsert_activities([{
            "id": "seg_parallel_1",
            "fecha": "2026-12-07",
            "tipo": "Carrera",
            "nombre": "Test Calle Paralela",
            "duracion_min": 5.0,
            "distancia_km": 1.0,
            "frecuencia_cardiaca_media": 155,
            "polyline": parallel,
        }])

        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute("SELECT activity_id FROM segment_efforts")
        ids = [r[0] for r in cur.fetchall()]
        conn.close()
        self.assertEqual(ids, ["seg_valid_1"])


if __name__ == "__main__":
    unittest.main()
