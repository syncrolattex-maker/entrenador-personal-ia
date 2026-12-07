import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

import analytics_engine
import database
import main


class RoutesGpx6ATests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_routes_6a.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _insert_activity(self, eid: str):
        # Points ~111m apart going north from 40.4000
        poly = [[round(40.4000 + i * 0.001, 6), -3.7000] for i in range(8)]
        elev = [600.0, 602.0, 608.0, 615.0, 620.0, 618.0, 612.0, 610.0]
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        cur.execute(
            f"""INSERT INTO activities
                (external_id, name, sport_type, distance_km, duration_min, avg_hr, elevation_gain, start_date, polyline_json)
                VALUES ({','.join([p]*9)})""",
            (eid, "Ruta Test", "running", 0.78, 5.0, 150, 20.0, "2026-06-25T08:00:00", json.dumps(poly)),
        )
        cur.execute(
            f"INSERT INTO activity_streams (activity_id, chart_series_json) VALUES ({p}, {p})",
            (eid, json.dumps({"elevation": elev})),
        )
        conn.commit()
        conn.close()

    def test_privacy_trim_profile_and_valid_gpx_xml(self):
        poly = [[round(40.4000 + i * 0.001, 6), -3.7000] for i in range(6)]
        elev = [100.0, 105.0, 110.0, 115.0, 112.0, 110.0]
        zones = [{"label": "Casa", "lat": 40.4000, "lon": -3.7000, "radius_m": 150.0, "enabled": 1}]

        trimmed_poly, trimmed_ele = analytics_engine.trim_polyline_privacy(poly, elev, zones)
        # First two points (0m and ~111m) are inside 150m radius -> 4 points remain
        self.assertEqual(len(trimmed_poly), 4)
        self.assertEqual(len(trimmed_ele), 4)

        prof = analytics_engine.compute_route_profile(trimmed_poly, trimmed_ele)
        self.assertGreater(prof["distance_m"], 300.0)
        self.assertAlmostEqual(prof["elevation_gain"], 5.0, delta=0.5)
        self.assertAlmostEqual(prof["elevation_loss"], 5.0, delta=0.5)

        gpx_xml = analytics_engine.build_gpx_xml("Subida & Retiro", "running", trimmed_poly, trimmed_ele)
        root = ET.fromstring(gpx_xml)
        self.assertTrue(root.tag.endswith("gpx"))
        trkpts = root.findall(".//{http://www.topografix.com/GPX/1/1}trkpt")
        self.assertEqual(len(trkpts), 4)

    def test_routes_privacy_and_gpx_endpoints(self):
        self._insert_activity("act-r-1")
        client = TestClient(main.app)

        unauth = client.get("/api/routes")
        self.assertIn(unauth.status_code, (401, 403))

        main.app.dependency_overrides[main.require_owner_session] = lambda: {"role": "owner"}

        # Add privacy zone covering first 2 points (~150m around 40.4000)
        pz_res = client.post(
            "/api/privacy-zones",
            json={"label": "Casa", "lat": 40.4000, "lon": -3.7000, "radius_m": 150.0},
        )
        self.assertEqual(pz_res.status_code, 200)
        zone_id = pz_res.json()["id"]

        r_res = client.post(
            "/api/routes/from-activity",
            json={"name": "Circuito Casa de Campo", "activity_id": "act-r-1", "apply_privacy": True},
        )
        self.assertEqual(r_res.status_code, 200)
        route_id = r_res.json()["route_id"]
        self.assertIsNotNone(route_id)

        list_res = client.get("/api/routes")
        self.assertEqual(list_res.status_code, 200)
        routes = list_res.json()["routes"]
        self.assertEqual(len(routes), 1)
        # 8 points minus 2 masked points = 6 points
        self.assertEqual(len(routes[0]["polyline"]), 6)

        gpx_res = client.get(f"/api/routes/{route_id}/gpx")
        self.assertEqual(gpx_res.status_code, 200)
        self.assertIn("application/gpx+xml", gpx_res.headers.get("content-type", ""))
        root = ET.fromstring(gpx_res.text)
        trkpts = root.findall(".//{http://www.topografix.com/GPX/1/1}trkpt")
        self.assertEqual(len(trkpts), 6)

        del_pz = client.delete(f"/api/privacy-zones/{zone_id}")
        self.assertEqual(del_pz.status_code, 200)
        self.assertEqual(len(client.get("/api/privacy-zones").json()["privacy_zones"]), 0)

        missing_gpx = client.get("/api/routes/999999/gpx")
        self.assertEqual(missing_gpx.status_code, 404)


if __name__ == "__main__":
    unittest.main()
