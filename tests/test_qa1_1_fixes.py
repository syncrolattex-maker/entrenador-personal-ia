import os
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

import analytics_engine as ae
import database
import garmin_client
import main


class TestQA11Fixes(unittest.TestCase):
    def setUp(self):
        self._auth_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_SESSION_SECRET": "test-qa11-secret",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "test-qa11-pass",
            },
        )
        self._auth_patch.start()

    def tearDown(self):
        self._auth_patch.stop()

    def _authed_client(self):
        client = TestClient(main.app)
        res = client.post("/api/auth/login", json={"username": "aaron", "password": "test-qa11-pass"})
        self.assertEqual(res.status_code, 200)
        client.headers["X-CSRF-Token"] = res.json()["csrf_token"]
        return client

    def test_p0_garmin_readonly_blocks_writes_and_reports_status(self):
        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}):
            self.assertTrue(garmin_client.is_garmin_readonly())

            class DummyAdapter(dict):
                pass

            adapter = {"kind": "garth", "client": object()}
            with self.assertRaises(RuntimeError):
                garmin_client._api_call(adapter, "/workout-service/workout", method="POST", json_body={})

            client = self._authed_client()
            r_send = client.post("/api/garmin/send-workout", json={"tipo_sesion": "Carrera"})
            self.assertEqual(r_send.status_code, 200)
            self.assertEqual(r_send.json().get("status"), "readonly_blocked")

            r_cal = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(r_cal.status_code, 200)
            self.assertEqual(r_cal.json().get("status"), "readonly_blocked")

            with patch.object(garmin_client, "has_garmin_write_session", return_value=True), \
                 patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
                 patch.object(garmin_client, "get_garmin_athlete_profile", return_value={"nombre": "Aarón"}):
                r_status = client.get("/api/garmin/status")
                self.assertEqual(r_status.status_code, 200)
                st = r_status.json()
                self.assertTrue(st["readonly"])
                self.assertTrue(st["write_connected"])

    def test_p1_data_health_endpoint_sqlite_and_mocked_postgres(self):
        client = self._authed_client()
        res = client.get("/api/data/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        health = body["health"]
        self.assertIn(health["db_backend"], ("sqlite", "postgresql"))
        self.assertIn("activities", health)
        self.assertIn("wellness", health)
        self.assertIn("garmin_workout_sync", health)
        raw_str = str(body).lower()
        for forbidden in ("password", "oauth_token", "gcdc_"):
            self.assertNotIn(forbidden, raw_str)

        # Mocked PostgreSQL path verification
        class FakePgCur:
            def __init__(self):
                self._idx = 0
                self.description = []

            def execute(self, sql, params=None):
                self._idx += 1
                if self._idx == 1:
                    self.description = [("total",), ("with_hr",), ("with_polyline",), ("earliest_date",), ("latest_date",)]
                    self._row = (12, 10, 8, "2026-10-01", "2026-12-03")
                elif self._idx in (2, 5, 6, 7):
                    self.description = [("cnt",)]
                    self._row = (5,)
                elif self._idx == 3:
                    self.description = [("total_days",), ("complete_days",), ("partial_days",), ("with_sleep",), ("with_hrv",), ("with_resting_hr",), ("latest_date",)]
                    self._row = (20, 18, 2, 18, 0, 20, "2026-12-03")
                else:
                    self.description = [("total_records",), ("scheduled_records",)]
                    self._row = (6, 6)

            def fetchone(self):
                return self._row

        class FakePgConn:
            def cursor(self):
                return FakePgCur()

            def close(self):
                pass

        with patch.object(database, "init_db"), \
             patch.object(database, "_get_conn", return_value=FakePgConn()), \
             patch.object(database, "is_postgres_active", return_value=True):
            pg_report = database.get_data_health_report()
            self.assertEqual(pg_report["db_backend"], "postgresql")
            self.assertEqual(pg_report["activities"]["total"], 12)
            self.assertEqual(pg_report["wellness"]["complete_days"], 18)
            self.assertEqual(pg_report["garmin_workout_sync"]["scheduled_records"], 6)

    def test_p2_ewma_ctl_atl_tsb_invariant_across_output_days_and_endpoints(self):
        ref = date(2026, 12, 3)
        summaries = []
        for i in range(160):
            d = ref - timedelta(days=159 - i)
            if i % 2 == 0:
                summaries.append({
                    "date": d.isoformat(),
                    "activities_count": 1,
                    "total_min": 45.0,
                    "relative_effort": 72.0 if (i % 4 == 0) else 50.0,
                })

        r14 = ae.compute_training_load_ewma(summaries, ref_date=ref, output_days=14)
        r30 = ae.compute_training_load_ewma(summaries, ref_date=ref, output_days=30)
        r90 = ae.compute_training_load_ewma(summaries, ref_date=ref, output_days=90)
        r180 = ae.compute_training_load_ewma(summaries, ref_date=ref, output_days=180)

        for r in (r14, r30, r90, r180):
            self.assertEqual(r["latest"]["ctl"], r90["latest"]["ctl"])
            self.assertEqual(r["latest"]["atl"], r90["latest"]["atl"])
            self.assertEqual(r["latest"]["tsb"], r90["latest"]["tsb"])
            self.assertEqual(r["sample_quality"], "high")

        # Historical dates in overlapping 14-day window must match identically
        map90 = {pt["date"]: pt for pt in r90["curve"]}
        for pt in r14["curve"]:
            self.assertEqual(pt["ctl"], map90[pt["date"]]["ctl"])
            self.assertEqual(pt["atl"], map90[pt["date"]]["atl"])
            self.assertEqual(pt["tsb"], map90[pt["date"]]["tsb"])

        # Endpoint parity: /api/dashboard/summary vs /api/analytics/overview vs /api/analytics/summit
        main._DASHBOARD_SUMMARY_CACHE["data"] = None
        main._DASHBOARD_SUMMARY_CACHE["expires_at"] = 0.0
        with patch.object(database, "get_daily_summaries", return_value=summaries), \
             patch.object(database, "get_activities_for_analytics", return_value=[]), \
             patch.object(database, "get_cached_hr_zones", return_value=[]), \
             patch.object(database, "get_personal_records", return_value=[]), \
             patch.object(database, "get_activities_paginated", return_value={"activities": [], "has_more": False}), \
             patch.object(database, "get_gear_list", return_value=[]):
            client = self._authed_client()
            ov = client.get("/api/analytics/overview?days=90").json()["training_load"]["latest"]
            sum_curve = client.get("/api/analytics/summit").json()["fitness_curve"]
            dash = client.get("/api/dashboard/summary").json()["training_load"]["latest"]
            self.assertEqual(dash["ctl"], ov["ctl"])
            self.assertEqual(dash["atl"], ov["atl"])
            self.assertEqual(dash["tsb"], ov["tsb"])
            self.assertEqual(sum_curve[-1]["ctl"], ov["ctl"])
            self.assertEqual(sum_curve[-1]["atl"], ov["atl"])
            self.assertEqual(sum_curve[-1]["tsb"], ov["tsb"])

        # Old active days (>42d ago) with 0 recent active days must NOT be "high"
        old_only = [
            {
                "date": (ref - timedelta(days=120 + i)).isoformat(),
                "activities_count": 1,
                "total_min": 45.0,
                "relative_effort": 60.0,
            }
            for i in range(30)
        ]
        r_old = ae.compute_training_load_ewma(old_only, ref_date=ref, output_days=14)
        self.assertEqual(r_old["sample_quality"], "insufficient")
        self.assertEqual(r_old["recent_42d_active_days"], 0)
