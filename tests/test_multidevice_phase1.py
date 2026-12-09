import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import device_providers
import main


class MultiDevicePhase1Tests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_multidevice_p1.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_token_encryption_state_and_refresh_helpers(self):
        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "test-master-key-32-bytes"}):
            enc = device_providers.encrypt_oauth_token("secret-access-token-123")
            self.assertTrue(enc.startswith("enc:v1:"))
            self.assertNotIn("secret-access-token-123", enc)
            self.assertEqual(device_providers.decrypt_oauth_token(enc), "secret-access-token-123")
            # Tampered ciphertext must fail verification
            tampered = enc[:-4] + ("AAAA" if enc[-4:] != "AAAA" else "BBBB")
            self.assertIsNone(device_providers.decrypt_oauth_token(tampered))

            st = device_providers.create_oauth_state("maria", "coros")
            parsed = device_providers.verify_oauth_state(st)
            self.assertEqual(parsed, {"user_id": "maria", "provider": "coros"})
            self.assertIsNone(device_providers.verify_oauth_state(st + "x"))

        soon = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        later = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.assertTrue(device_providers.token_needs_refresh(soon, margin_sec=300))
        self.assertFalse(device_providers.token_needs_refresh(later, margin_sec=300))

    def test_v5_migration_and_oauth_storage_never_exposes_tokens(self):
        with patch.dict(os.environ, {"AARONFIT_TOKEN_ENCRYPTION_KEY": "secret-key-abc"}):
            enc_acc = device_providers.encrypt_oauth_token("coros-acc-xyz")
            enc_ref = device_providers.encrypt_oauth_token("coros-ref-999")

            database.upsert_device_connection_oauth(
                "maria",
                "coros",
                status="connected",
                auth_type="oauth2",
                account_label="maria@coros",
                access_token_enc=enc_acc,
                refresh_token_enc=enc_ref,
                expires_at="2026-12-10T12:00:00+00:00",
                external_user_id="coros_u_42",
                scopes="workout:read workout:write",
            )

            public_conns = database.get_device_connections("maria")
            self.assertEqual(len(public_conns), 1)
            self.assertEqual(public_conns[0]["provider"], "coros")
            self.assertNotIn("access_token_enc", public_conns[0])
            self.assertNotIn("refresh_token_enc", public_conns[0])

            raw_row = database.get_device_connection_oauth("maria", "coros")
            self.assertIsNotNone(raw_row)
            self.assertEqual(device_providers.decrypt_oauth_token(raw_row["access_token_enc"]), "coros-acc-xyz")
            self.assertEqual(device_providers.decrypt_oauth_token(raw_row["refresh_token_enc"]), "coros-ref-999")

    def test_multi_user_data_isolation_across_queries(self):
        conn = database._get_conn()
        cur = conn.cursor()
        p = database._ph(conn)
        poly = [[40.41, -3.70], [40.42, -3.71]]
        cur.execute(
            f"INSERT INTO activities (external_id, sport_type, name, distance_km, duration_min, start_date, polyline_json, user_id) VALUES ({','.join([p]*8)})",
            ("a-act-1", "running", "Aaron Run", 10.0, 50.0, "2026-12-01T08:00:00", json.dumps(poly), "aaron"),
        )
        cur.execute(
            f"INSERT INTO activities (external_id, sport_type, name, distance_km, duration_min, start_date, polyline_json, user_id) VALUES ({','.join([p]*8)})",
            ("m-act-1", "cycling", "Maria Ride", 35.0, 80.0, "2026-12-02T08:00:00", json.dumps(poly), "maria"),
        )
        conn.commit()
        conn.close()

        database.save_privacy_zone("Casa Aaron", 40.41, -3.70, 200.0, user_id="aaron")
        database.save_privacy_zone("Casa Maria", 41.38, 2.17, 200.0, user_id="maria")
        database.create_route_from_activity("Ruta Aaron", "a-act-1", apply_privacy=False, user_id="aaron")
        database.create_route_from_activity("Ruta Maria", "m-act-1", apply_privacy=False, user_id="maria")
        database.save_training_goal("weekly", "running", 30.0, 3, "Meta Aaron", user_id="aaron")
        database.save_training_goal("weekly", "cycling", 120.0, 3, "Meta Maria", user_id="maria")
        database.add_or_update_gear("Bici Maria", "bike", "Canyon", 0.0, 3000.0, user_id="maria")

        aaron_acts = database.get_activities_paginated(user_id="aaron")["activities"]
        maria_acts = database.get_activities_paginated(user_id="maria")["activities"]
        self.assertEqual([a["external_id"] for a in aaron_acts], ["a-act-1"])
        self.assertEqual([a["external_id"] for a in maria_acts], ["m-act-1"])

        self.assertIsNone(database.get_activity_detail("m-act-1", user_id="aaron"))
        self.assertEqual([r["name"] for r in database.get_routes(user_id="aaron")], ["Ruta Aaron"])
        self.assertEqual([r["name"] for r in database.get_routes(user_id="maria")], ["Ruta Maria"])
        self.assertEqual([z["label"] for z in database.get_privacy_zones(user_id="aaron")], ["Casa Aaron"])
        self.assertEqual([g["label"] for g in database.get_training_goals(user_id="maria")], ["Meta Maria"])
        self.assertEqual([g["name"] for g in database.get_gear_list(user_id="maria")], ["Bici Maria"])

        # Cross-user delete must not delete Aaron's privacy zone
        aaron_pz_id = database.get_privacy_zones(user_id="aaron")[0]["id"]
        database.delete_privacy_zone(aaron_pz_id, user_id="maria")
        self.assertEqual(len(database.get_privacy_zones(user_id="aaron")), 1)

    def test_provider_registry_and_endpoints(self):
        client = TestClient(main.app)
        self.assertIn(client.get("/api/devices/providers").status_code, (401, 403))

        main.app.dependency_overrides[main.require_owner_session] = lambda: "maria"

        # Note: override bypasses require_owner_session body, so test both matrix and authorize
        res = client.get("/api/devices/providers")
        self.assertEqual(res.status_code, 200)
        providers = res.json()["providers"]
        ids = [p["provider"] for p in providers]
        self.assertEqual(ids, ["garmin", "strava", "intervals_icu", "polar", "coros", "suunto", "apple_health", "wahoo"])

        # Missing env vars -> 400 clear message
        with patch.dict(os.environ, {"COROS_CLIENT_ID": "", "COROS_CLIENT_SECRET": ""}):
            unconf = client.get("/api/devices/coros/authorize")
            self.assertEqual(unconf.status_code, 400)

        # Configured -> 200 with valid authorize_url & signed state
        with patch.dict(os.environ, {"COROS_CLIENT_ID": "cid-coros", "COROS_CLIENT_SECRET": "sec-coros"}):
            auth_res = client.get("/api/devices/coros/authorize?redirect_uri=https://app.test/cb")
            self.assertEqual(auth_res.status_code, 200)
            url = auth_res.json()["authorize_url"]
            self.assertIn("open.coros.com/oauth2/authorize", url)
            self.assertIn("client_id=cid-coros", url)

        unknown = client.get("/api/devices/unknown_brand/authorize")
        self.assertEqual(unknown.status_code, 404)

        disc = client.delete("/api/devices/coros")
        self.assertEqual(disc.status_code, 200)


if __name__ == "__main__":
    unittest.main()
