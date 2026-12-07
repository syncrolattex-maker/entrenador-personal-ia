import base64
import os
import struct
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import auth
import database
import ingest_engine
import main


def _build_minimal_fit_bytes() -> bytes:
    """Builds a valid little-endian .FIT binary payload with file_id (Coros), session, and 2 record messages."""
    body = bytearray()

    # Local 0 -> global 0 (file_id): field 1 manufacturer (uint16, 2B, 0x84)
    body += bytes([0x40, 0x00, 0x00, 0x00, 0x00, 0x01, 1, 2, 0x84])
    body += bytes([0x00]) + struct.pack("<H", 294)  # Coros

    # Local 1 -> global 18 (session):
    # field 253 timestamp (uint32 0x86), 2 start_time (0x86), 5 sport (uint8 0x02),
    # 7 total_elapsed_time (uint32 0x86), 8 total_timer_time (0x86), 9 total_distance (0x86),
    # 16 avg_hr (uint8 0x02), 17 max_hr (uint8 0x02), 22 total_ascent (uint16 0x84)
    s_fields = [
        (253, 4, 0x86), (2, 4, 0x86), (5, 1, 0x02),
        (7, 4, 0x86), (8, 4, 0x86), (9, 4, 0x86),
        (16, 1, 0x02), (17, 1, 0x02), (22, 2, 0x84),
    ]
    body += bytes([0x41, 0x00, 0x00]) + struct.pack("<H", 18) + bytes([len(s_fields)])
    for fn, fs, ft in s_fields:
        body += bytes([fn, fs, ft])

    ts0 = 1165500000  # seconds since 1989-12-31
    body += bytes([0x01]) + struct.pack("<IIBIIIBBH", ts0, ts0, 1, 1800000, 1740000, 500000, 151, 174, 85)

    # Local 2 -> global 20 (record):
    # 253 timestamp (0x86), 0 lat (sint32 0x85), 1 lon (sint32 0x85),
    # 78 enhanced_altitude (uint32 0x86), 3 hr (uint8 0x02), 5 distance (uint32 0x86)
    r_fields = [(253, 4, 0x86), (0, 4, 0x85), (1, 4, 0x85), (78, 4, 0x86), (3, 1, 0x02), (5, 4, 0x86)]
    body += bytes([0x42, 0x00, 0x00]) + struct.pack("<H", 20) + bytes([len(r_fields)])
    for fn, fs, ft in r_fields:
        body += bytes([fn, fs, ft])

    lat1 = int(39.4699 * (2 ** 31) / 180.0)
    lon1 = int(-0.3763 * (2 ** 31) / 180.0)
    lat2 = int(39.4750 * (2 ** 31) / 180.0)
    lon2 = int(-0.3710 * (2 ** 31) / 180.0)
    alt1 = int((120.0 + 500.0) * 5)
    alt2 = int((138.0 + 500.0) * 5)

    body += bytes([0x02]) + struct.pack("<IiiIBI", ts0, lat1, lon1, alt1, 142, 0)
    body += bytes([0x02]) + struct.pack("<IiiIBI", ts0 + 300, lat2, lon2, alt2, 158, 105000)

    # 14-byte FIT header + body + 2-byte dummy CRC
    header = struct.pack("<BBHI4sH", 14, 0x20, 2100, len(body), b".FIT", 0)
    return header + bytes(body) + b"\x00\x00"


SAMPLE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Apple Watch HealthFit" xmlns="http://www.topografix.com/GPX/1/1" xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
  <trk>
    <name>Rodaje Rio Turia</name>
    <type>running</type>
    <trkseg>
      <trkpt lat="39.4699" lon="-0.3763">
        <ele>15.0</ele>
        <time>2026-12-06T08:00:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>138</gpxtpx:hr><gpxtpx:cad>84</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions>
      </trkpt>
      <trkpt lat="39.4750" lon="-0.3700">
        <ele>24.0</ele>
        <time>2026-12-06T08:05:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>152</gpxtpx:hr><gpxtpx:cad>88</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions>
      </trkpt>
      <trkpt lat="39.4800" lon="-0.3630">
        <ele>28.0</ele>
        <time>2026-12-06T08:10:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>160</gpxtpx:hr><gpxtpx:cad>90</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions>
      </trkpt>
    </trkseg>
  </trk>
</gpx>
"""

SAMPLE_TCX = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" xmlns:ns3="http://www.garmin.com/xmlschemas/ActivityExtension/v2">
  <Activities>
    <Activity Sport="Biking">
      <Id>2026-12-05T09:00:00Z</Id>
      <Lap StartTime="2026-12-05T09:00:00Z">
        <Calories>420</Calories>
        <Track>
          <Trackpoint>
            <Time>2026-12-05T09:00:00Z</Time>
            <Position><LatitudeDegrees>39.4000</LatitudeDegrees><LongitudeDegrees>-0.4000</LongitudeDegrees></Position>
            <AltitudeMeters>50.0</AltitudeMeters>
            <DistanceMeters>0.0</DistanceMeters>
            <HeartRateBpm><Value>130</Value></HeartRateBpm>
            <Cadence>82</Cadence>
            <Extensions><ns3:TPX><ns3:Watts>210</ns3:Watts></ns3:TPX></Extensions>
          </Trackpoint>
          <Trackpoint>
            <Time>2026-12-05T09:10:00Z</Time>
            <Position><LatitudeDegrees>39.4200</LatitudeDegrees><LongitudeDegrees>-0.4100</LongitudeDegrees></Position>
            <AltitudeMeters>95.0</AltitudeMeters>
            <DistanceMeters>3200.0</DistanceMeters>
            <HeartRateBpm><Value>154</Value></HeartRateBpm>
            <Cadence>88</Cadence>
            <Extensions><ns3:TPX><ns3:Watts>245</ns3:Watts></ns3:TPX></Extensions>
          </Trackpoint>
        </Track>
      </Lap>
      <Creator><Name>Polar Vantage V3</Name></Creator>
    </Activity>
  </Activities>
</TrainingCenterDatabase>
"""


class TestMultiDeviceIngest21(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_ingest_21.db"
        database._DB_INITIALIZED = False
        database.init_db()

        self._orig_env = {
            "AARONFIT_SESSION_SECRET": os.environ.get("AARONFIT_SESSION_SECRET"),
            "AARONFIT_AUTH_USERNAME": os.environ.get("AARONFIT_AUTH_USERNAME"),
            "AARONFIT_AUTH_PASSWORD_HASH": os.environ.get("AARONFIT_AUTH_PASSWORD_HASH"),
            "AARONFIT_ALLOWED_ORIGINS": os.environ.get("AARONFIT_ALLOWED_ORIGINS"),
            "AARONFIT_GARMIN_READONLY": os.environ.get("AARONFIT_GARMIN_READONLY"),
        }
        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-21"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass21!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.client = TestClient(main.app)
        login_res = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass21!"})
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

    def test_01_source_priority_and_enrichment_protection(self):
        self.assertGreater(ingest_engine.get_source_priority("Garmin Connect"), ingest_engine.get_source_priority("Strava"))
        self.assertGreater(ingest_engine.get_source_priority("Coros FIT"), ingest_engine.get_source_priority("GPX File"))
        self.assertFalse(ingest_engine.should_enrich_existing("Garmin Connect", "Strava"))
        self.assertTrue(ingest_engine.should_enrich_existing("Strava", "Polar"))

        # Insert Strava activity without power/cadence, then enrich with higher-priority Polar record
        database.upsert_activities([{
            "id": "strava_500",
            "fecha": "2026-12-01",
            "tipo": "Ciclismo",
            "nombre": "Salida Bici",
            "duracion_min": 60,
            "distancia_km": 30.0,
            "fuente": "Strava",
        }])
        inserted = database.upsert_activities([{
            "id": "polar_500",
            "fecha": "2026-12-01",
            "tipo": "Ciclismo",
            "nombre": "Salida Bici",
            "duracion_min": 60,
            "distancia_km": 30.0,
            "avg_temp_c": 18.5,
            "cadencia_media": 86,
            "fuente": "Polar",
        }])
        self.assertEqual(inserted, 0)
        detail = database.get_activity_detail("strava_500")
        self.assertEqual(detail["avg_temp_c"], 18.5)
        self.assertEqual(detail["avg_cadence"], 86)

    def test_02_multi_user_isolation_and_device_connections(self):
        database.upsert_device_connection("aaron", "garmin", status="connected", account_label="Garmin Fenix")
        database.upsert_device_connection("maria", "polar", status="connected", account_label="Polar Pacer")

        aaron_devs = database.get_device_connections("aaron")
        maria_devs = database.get_device_connections("maria")
        self.assertEqual(len(aaron_devs), 1)
        self.assertEqual(aaron_devs[0]["provider"], "garmin")
        self.assertEqual(len(maria_devs), 1)
        self.assertEqual(maria_devs[0]["provider"], "polar")

        self.assertTrue(database.disconnect_device_connection("maria", "polar"))
        self.assertEqual(database.get_device_connections("maria")[0]["status"], "disconnected")

        # Two different users can log the same race date/sport/distance without fuzzy deduplication collision
        n1 = database.upsert_activities([{
            "id": "race_aaron_1",
            "user_id": "aaron",
            "fecha": "2026-12-04",
            "tipo": "Carrera",
            "nombre": "10K Valencia",
            "duracion_min": 45,
            "distancia_km": 10.0,
            "fuente": "Garmin Connect",
        }], user_id="aaron")
        n2 = database.upsert_activities([{
            "id": "race_maria_1",
            "user_id": "maria",
            "fecha": "2026-12-04",
            "tipo": "Carrera",
            "nombre": "10K Valencia",
            "duracion_min": 45,
            "distancia_km": 10.0,
            "fuente": "Polar",
        }], user_id="maria")
        self.assertEqual(n1, 1)
        self.assertEqual(n2, 1)

    def test_03_gpx_parser_extracts_polyline_splits_and_hr(self):
        parsed = ingest_engine.parse_activity_file("turia.gpx", SAMPLE_GPX)
        act = parsed["activity"]
        stream = parsed["stream"]
        self.assertEqual(act["tipo"], "Carrera")
        self.assertEqual(act["nombre"], "Rodaje Rio Turia")
        self.assertEqual(act["fecha"], "2026-12-06")
        self.assertEqual(act["duracion_min"], 10.0)
        self.assertGreater(act["distancia_km"], 1.3)
        self.assertEqual(act["frecuencia_cardiaca_media"], 150)
        self.assertEqual(len(stream["polyline"]), 3)
        self.assertGreaterEqual(len(stream["splits"]), 1)

    def test_04_tcx_parser_extracts_power_cadence_and_device(self):
        parsed = ingest_engine.parse_activity_file("ride.tcx", SAMPLE_TCX)
        act = parsed["activity"]
        self.assertEqual(act["tipo"], "Ciclismo")
        self.assertEqual(act["device_name"], "Polar Vantage V3")
        self.assertEqual(act["calorias"], 420)
        self.assertEqual(act["avg_power_w"], 227.5)
        self.assertEqual(act["distancia_km"], 3.2)

    def test_05_fit_binary_parser_extracts_coros_session_and_records(self):
        fit_bytes = _build_minimal_fit_bytes()
        parsed = ingest_engine.parse_activity_file("coros_run.fit", fit_bytes)
        act = parsed["activity"]
        stream = parsed["stream"]
        self.assertEqual(act["device_name"], "Coros")
        self.assertEqual(act["fuente"], "Coros FIT")
        self.assertEqual(act["tipo"], "Carrera")
        self.assertEqual(act["distancia_km"], 5.0)
        self.assertEqual(act["duracion_min"], 29.0)
        self.assertEqual(act["elapsed_duration_min"], 30.0)
        self.assertEqual(act["frecuencia_cardiaca_media"], 151)
        self.assertEqual(len(stream["polyline"]), 2)
        self.assertEqual(len(stream["splits"]), 1)

    def test_06_api_import_file_and_devices_endpoints(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.get("/api/devices").status_code, 401)
        self.assertEqual(anon.post("/api/activities/import-file", json={"filename": "a.gpx", "content_base64": "eA=="}).status_code, 401)

        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.csrf_token}
        bad = self.client.post("/api/activities/import-file", json={"filename": "bad.gpx", "content_base64": "not-base64!!!"}, headers=headers)
        self.assertEqual(bad.status_code, 400)

        b64_gpx = base64.b64encode(SAMPLE_GPX).decode("ascii")
        ok1 = self.client.post("/api/activities/import-file", json={"filename": "turia.gpx", "content_base64": b64_gpx}, headers=headers)
        self.assertEqual(ok1.status_code, 200)
        body = ok1.json()
        self.assertEqual(body["inserted"], 1)
        self.assertEqual(body["polyline_points"], 3)

        # Re-importing same GPX must deduplicate cleanly
        ok2 = self.client.post("/api/activities/import-file", json={"filename": "turia.gpx", "content_base64": b64_gpx}, headers=headers)
        self.assertEqual(ok2.status_code, 200)
        self.assertEqual(ok2.json()["inserted"], 0)
        self.assertEqual(ok2.json()["already_existing"], 1)

        # Telemetry stream persisted and readable via /api/activities/{id}
        det = self.client.get(f"/api/activities/{body['activity_id']}")
        self.assertEqual(det.status_code, 200)
        self.assertEqual(len(det.json()["polyline"]), 3)

        devs = self.client.get("/api/devices")
        self.assertEqual(devs.status_code, 200)
        prov_ids = [d["provider"] for d in devs.json()["devices"]]
        self.assertIn("garmin", prov_ids)
        self.assertIn("strava", prov_ids)
        self.assertIn("fit_tcx_gpx", prov_ids)


if __name__ == "__main__":
    unittest.main()
