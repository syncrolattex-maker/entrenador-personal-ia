"""
tests/test_garmin_idempotent_sync.py — Comprehensive idempotency tests for
Garmin Connect workout library sync, calendar scheduling, timeout recovery,
concurrency, pagination, and activity deduplication.
"""
import copy
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import database
import garmin_client


class FakeGarminServer:
    """In-memory stateful Garmin Connect API mock tracking exact HTTP calls."""

    def __init__(self, page_limit: int = 100):
        self.workouts = []
        self.scheduled = []
        self.next_wid = 1000
        self.next_sid = 5000
        self.page_limit = page_limit
        self.calls = []  # list of (method, path, payload/params)
        self.lock = threading.Lock()
        self.post_workout_hook = None
        self.post_schedule_hook = None
        self.get_workouts_error = None
        self.put_workout_error = None

    def count_calls(self, method: str, path_prefix: str) -> int:
        with self.lock:
            return sum(1 for m, p, _ in self.calls if m == method and p.startswith(path_prefix))

    def connectapi(self, path: str, method: str = "GET", json=None, params=None):
        with self.lock:
            self.calls.append((method, path, copy.deepcopy(json if json is not None else params)))

        if method == "GET" and path == "/workout-service/workouts":
            if self.get_workouts_error:
                raise self.get_workouts_error
            start = int((params or {}).get("start", 0))
            limit = int((params or {}).get("limit", self.page_limit))
            with self.lock:
                return copy.deepcopy(self.workouts[start : start + limit])

        if method == "GET" and path.startswith("/workout-service/workout/"):
            wid = path.rsplit("/", 1)[-1]
            with self.lock:
                for w in self.workouts:
                    if str(w.get("workoutId")) == str(wid):
                        return copy.deepcopy(w)
            return None

        if method == "POST" and path == "/workout-service/workout":
            if self.post_workout_hook:
                self.post_workout_hook(json)
            with self.lock:
                self.next_wid += 1
                created = copy.deepcopy(json)
                created["workoutId"] = self.next_wid
                self.workouts.append(created)
                return {"workoutId": self.next_wid}

        if method == "PUT" and path.startswith("/workout-service/workout/"):
            if self.put_workout_error:
                raise self.put_workout_error
            wid = path.rsplit("/", 1)[-1]
            with self.lock:
                for idx, w in enumerate(self.workouts):
                    if str(w.get("workoutId")) == str(wid):
                        updated = copy.deepcopy(json)
                        updated["workoutId"] = w["workoutId"]
                        self.workouts[idx] = updated
                        return {"workoutId": w["workoutId"]}
            raise RuntimeError("Workout not found for PUT")

        if method == "GET" and path.startswith("/calendar-service/year/"):
            with self.lock:
                items = [
                    {
                        "id": s["id"],
                        "itemType": "workout",
                        "workoutId": s["workoutId"],
                        "date": s["date"],
                    }
                    for s in self.scheduled
                ]
                return {"calendarItems": items}

        if method == "POST" and path.startswith("/workout-service/schedule/"):
            wid = path.rsplit("/", 1)[-1]
            if self.post_schedule_hook:
                self.post_schedule_hook(wid, json)
            with self.lock:
                self.next_sid += 1
                entry = {
                    "id": self.next_sid,
                    "workoutId": int(wid) if str(wid).isdigit() else wid,
                    "date": str((json or {}).get("date"))[:10],
                }
                self.scheduled.append(entry)
                return {"workoutScheduleId": self.next_sid}

        raise AssertionError(f"Unexpected Garmin API call: {method} {path}")


def _sample_run_workout(title="Rodaje Base", duration_min=40, fecha="2026-12-01", local_id=None):
    w = {
        "tipo_sesion": "Carrera",
        "titulo": title,
        "fecha": fecha,
        "phases": [
            {"name": "Calentamiento", "duration_seconds": 600, "pace": "5:30/km"},
            {"name": "Bloque Principal", "duration_seconds": duration_min * 60, "pace": "4:50/km"},
        ],
    }
    if local_id:
        w["local_session_id"] = local_id
    return w


class TestGarminIdempotentSync(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_garmin_sync.db"
        self.orig_db_path = database.LOCAL_DB_PATH
        self.orig_db_init = database._DB_INITIALIZED
        self._orig_get_adapter = garmin_client._get_active_write_adapter
        database.LOCAL_DB_PATH = self.db_path
        database._DB_INITIALIZED = False
        with patch.object(database, "_use_postgres", return_value=False):
            database.init_db()
        self.server = FakeGarminServer()

    def tearDown(self):
        garmin_client._get_active_write_adapter = self._orig_get_adapter
        database.LOCAL_DB_PATH = self.orig_db_path
        database._DB_INITIALIZED = self.orig_db_init
        self.tmpdir.cleanup()

    def _run_sync(self, workout, **kwargs):
        adapter = {"kind": "garth", "client": self.server}
        with patch.object(database, "_use_postgres", return_value=False), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value=adapter):
            return garmin_client.sync_workout_to_garmin_idempotent(workout, **kwargs)

    def test_1_and_2_first_sync_creates_second_reuses_zero_post(self):
        w = _sample_run_workout(local_id="sess_1")
        r1 = self._run_sync(w)
        self.assertEqual(r1["upload_status"], "uploaded")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

        r2 = self._run_sync(w)
        self.assertEqual(r2["upload_status"], "already_exists")
        self.assertEqual(r2["workout_id"], r1["workout_id"])
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_3_and_4_first_schedule_and_second_already_scheduled(self):
        w = _sample_run_workout(local_id="sess_sched", fecha="2026-12-02")
        r1 = self._run_sync(w)
        self.assertEqual(r1["schedule_status"], "scheduled")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

        r2 = self._run_sync(w)
        self.assertEqual(r2["status"], "already_scheduled")
        self.assertEqual(r2["schedule_status"], "already_scheduled")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

    def test_5_existing_template_reused_on_different_date(self):
        w1 = _sample_run_workout(local_id="sess_d1", fecha="2026-12-03")
        r1 = self._run_sync(w1)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

        w2 = _sample_run_workout(local_id="sess_d2", fecha="2026-12-10")
        r2 = self._run_sync(w2)
        self.assertEqual(r2["upload_status"], "already_exists")
        self.assertEqual(r2["workout_id"], r1["workout_id"])
        self.assertEqual(r2["schedule_status"], "scheduled")
        # Still only 1 template POST, 2 schedule POSTs (one per date)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 2)

    def test_6_same_name_different_structure_not_confused(self):
        w_short = _sample_run_workout(title="Series Z4", duration_min=20, fecha="2026-12-04", local_id="s_a")
        w_long = _sample_run_workout(title="Series Z4", duration_min=45, fecha="2026-12-05", local_id="s_b")
        ra = self._run_sync(w_short)
        rb = self._run_sync(w_long)
        self.assertNotEqual(ra["workout_id"], rb["workout_id"])
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 2)

    def test_7_modified_workout_updates_existing_via_put_preserving_schedule(self):
        w = _sample_run_workout(title="Tempo", duration_min=30, fecha="2026-12-06", local_id="sess_mod")
        r1 = self._run_sync(w)
        wid = r1["workout_id"]

        w_mod = _sample_run_workout(title="Tempo", duration_min=35, fecha="2026-12-06", local_id="sess_mod")
        r2 = self._run_sync(w_mod)
        self.assertEqual(r2["upload_status"], "updated")
        self.assertEqual(r2["workout_id"], wid)
        self.assertEqual(r2["schedule_status"], "already_scheduled")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertEqual(self.server.count_calls("PUT", f"/workout-service/workout/{wid}"), 1)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

    def test_8_timeout_after_garmin_created_template_recovers_without_second_post(self):
        w = _sample_run_workout(title="Timeout Upload", fecha="2026-12-07", local_id="sess_to_up")

        def create_then_timeout(payload):
            with self.server.lock:
                self.server.next_wid += 1
                c = copy.deepcopy(payload)
                c["workoutId"] = self.server.next_wid
                self.server.workouts.append(c)
            raise requests.Timeout("Read timed out after workout creation")

        self.server.post_workout_hook = create_then_timeout
        r1 = self._run_sync(w)
        self.assertEqual(r1["upload_status"], "uploaded")
        self.assertIsNotNone(r1["workout_id"])
        # Exactly 1 POST despite timeout; recovered via GET library lookup!
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_9_timeout_after_schedule_recovers_from_calendar_without_second_post(self):
        w = _sample_run_workout(title="Timeout Sched", fecha="2026-12-08", local_id="sess_to_sc")

        def sched_then_timeout(wid, payload):
            with self.server.lock:
                self.server.next_sid += 1
                self.server.scheduled.append({
                    "id": self.server.next_sid,
                    "workoutId": int(wid),
                    "date": str((payload or {}).get("date"))[:10],
                })
            raise requests.Timeout("Read timed out after scheduling")

        self.server.post_schedule_hook = sched_then_timeout
        r1 = self._run_sync(w)
        self.assertEqual(r1["schedule_status"], "scheduled")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

    def test_10_concurrent_syncs_never_duplicate_posts(self):
        w = _sample_run_workout(title="Concurrent", fecha="2026-12-09", local_id="sess_conc")
        results = []
        errs = []
        adapter = {"kind": "garth", "client": self.server}

        def worker():
            try:
                results.append(garmin_client.sync_workout_to_garmin_idempotent(copy.deepcopy(w)))
            except Exception as exc:
                errs.append(exc)

        with patch.object(database, "_use_postgres", return_value=False), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value=adapter):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(errs, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

    def test_11_workout_exists_in_garmin_without_local_db_row(self):
        w = _sample_run_workout(title="Preexisting", fecha="2026-12-11", local_id="sess_pre")
        payload = garmin_client._build_garmin_connect_workout_json(w)
        payload["workoutId"] = 7777
        self.server.workouts.append(payload)

        r1 = self._run_sync(w)
        self.assertEqual(r1["upload_status"], "already_exists")
        self.assertEqual(str(r1["workout_id"]), "7777")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 1)

    def test_12_and_13_garmin_fetch_failure_and_auth_error_never_post(self):
        w = _sample_run_workout(title="Fail Fetch", fecha="2026-12-12", local_id="sess_err")
        self.server.get_workouts_error = requests.ConnectionError("Network down")
        r_net = self._run_sync(w)
        self.assertEqual(r_net["status"], "error")
        self.assertEqual(r_net["error_type"], "fetch_error")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)

        self.server.get_workouts_error = RuntimeError("401 Unauthorized")
        r_auth = self._run_sync(w)
        self.assertEqual(r_auth["status"], "error")
        self.assertEqual(r_auth["error_type"], "auth_error")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)

    def test_14_library_pagination_finds_workout_on_later_page(self):
        # Put 105 dummy workouts on page 1, and our target on page 2 (index 105)
        for i in range(105):
            self.server.workouts.append({
                "workoutId": 2000 + i,
                "workoutName": f"Other {i}",
                "sportType": {"sportTypeKey": "running"},
                "workoutSegments": [{"workoutSteps": []}],
            })
        w = _sample_run_workout(title="Page Two", fecha="2026-12-13", local_id="sess_p2")
        target_payload = garmin_client._build_garmin_connect_workout_json(w)
        target_payload["workoutId"] = 9999
        self.server.workouts.append(target_payload)

        r1 = self._run_sync(w)
        self.assertEqual(r1["upload_status"], "already_exists")
        self.assertEqual(str(r1["workout_id"]), "9999")
        self.assertEqual(self.server.count_calls("GET", "/workout-service/workouts"), 2)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)

    def test_15_activity_import_deduplication_by_external_id(self):
        act = {
            "id": "garmin_act_12345",
            "fecha": "2026-12-01",
            "tipo": "Carrera",
            "nombre": "Rodaje 10K",
            "distancia_km": 10.0,
            "duracion_min": 48,
            "desnivel_m": 65,
        }
        with patch.object(database, "_use_postgres", return_value=False):
            ins1 = database.upsert_activities([act])
            ins2 = database.upsert_activities([act])
            page = database.get_activities_paginated(limit=50, offset=0)

        self.assertEqual(ins1, 1)
        self.assertEqual(ins2, 0)
        matching = [a for a in page["activities"] if a.get("external_id") == "garmin_act_12345"]
        self.assertEqual(len(matching), 1)

    def test_16_distributed_db_lock_across_vercel_instances_and_stale_recovery(self):
        with patch.object(database, "_use_postgres", return_value=False):
            # Instance A claims lock
            c1 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_dist", "fp1", "ch1",
                scheduled_date="2026-12-15", owner_id="vercel_inst_A", lock_ttl_sec=30
            )
            self.assertTrue(c1["acquired"])
            # Instance B (different process, no shared threading.Lock) is blocked
            c2 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_dist", "fp1", "ch1",
                scheduled_date="2026-12-15", owner_id="vercel_inst_B", lock_ttl_sec=30
            )
            self.assertFalse(c2["acquired"])

            # Release by A, then B acquires
            database.release_garmin_sync_lock("aaron@test.com", "sess_dist", "vercel_inst_A")
            c3 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_dist", "fp1", "ch1",
                scheduled_date="2026-12-15", owner_id="vercel_inst_B", lock_ttl_sec=30
            )
            self.assertTrue(c3["acquired"])

            # Simulate crashed Instance B with stale locked_at (60s ago)
            conn = database._get_conn()
            conn.execute(
                "UPDATE garmin_workout_sync SET locked_at = ? WHERE local_session_id = ?",
                ("2020-01-01T00:00:00", "sess_dist"),
            )
            conn.commit()
            conn.close()

            # Instance C reclaims expired lock
            c4 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_dist", "fp1", "ch1",
                scheduled_date="2026-12-15", owner_id="vercel_inst_C", lock_ttl_sec=30
            )
            self.assertTrue(c4["acquired"])

    def test_17_put_completeness_with_intervals_and_blocks_partial_put(self):
        w_intervals = {
            "local_session_id": "sess_put_full",
            "tipo_sesion": "Carrera",
            "titulo": "Intervalos 2x3m",
            "fecha": "2026-12-16",
            "phases": [
                {"name": "Calentamiento", "duration_seconds": 600, "pace": "5:30/km"},
                {"name": "Intervalo 1", "duration_seconds": 180, "pace": "4:00/km"},
                {"name": "Recuperación", "duration_seconds": 90},
                {"name": "Intervalo 2", "duration_seconds": 180, "pace": "4:00/km"},
                {"name": "Recuperación", "duration_seconds": 90},
            ],
        }
        r1 = self._run_sync(w_intervals, reconcile_delay_sec=0)
        wid = r1["workout_id"]

        # Modify interval duration -> triggers full-document PUT
        w_mod = copy.deepcopy(w_intervals)
        w_mod["phases"][1]["duration_seconds"] = 240
        w_mod["phases"][3]["duration_seconds"] = 240
        r2 = self._run_sync(w_mod, reconcile_delay_sec=0)
        self.assertEqual(r2["upload_status"], "updated")

        put_calls = [p for m, path, p in self.server.calls if m == "PUT" and path == f"/workout-service/workout/{wid}"]
        self.assertEqual(len(put_calls), 1)
        sent = put_calls[0]
        self.assertEqual(str(sent["workoutId"]), str(wid))
        self.assertTrue(sent["workoutName"].startswith("AaronFit"))
        self.assertEqual(sent["sportType"]["sportTypeKey"], "running")
        steps = sent["workoutSegments"][0]["workoutSteps"]
        self.assertEqual(len(steps), 2)  # Warmup + RepeatGroupDTO
        self.assertEqual(steps[1]["type"], "RepeatGroupDTO")
        self.assertEqual(steps[1]["numberOfIterations"], 2)
        self.assertEqual(len(steps[1]["workoutSteps"]), 2)  # Work + Rest

        # Partial payload guard
        self.assertFalse(garmin_client._is_complete_workout_payload({"workoutName": "X", "sportType": {"sportTypeKey": "running"}, "workoutSegments": [{"workoutSteps": []}]}))

    def test_18_eventual_consistency_unknown_then_reconcile_without_second_post(self):
        w = _sample_run_workout(title="Eventual", fecha="2026-12-17", local_id="sess_ev")

        def timeout_without_immediate_visibility(payload):
            raise requests.Timeout("Read timed out")

        self.server.post_workout_hook = timeout_without_immediate_visibility
        r1 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r1["status"], "unknown")
        self.assertEqual(r1["upload_status"], "unknown")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

        # Now Garmin finishes indexing the workout asynchronously
        created = garmin_client._build_garmin_connect_workout_json(w)
        created["workoutId"] = 8888
        self.server.workouts.append(created)

        # Second sync reconciles 'unknown' -> 'uploaded' with ZERO additional POST
        r2 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r2["upload_status"], "uploaded")
        self.assertEqual(str(r2["workout_id"]), "8888")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_19_calendar_consecutive_months_and_year_boundary(self):
        adapter = {"kind": "garth", "client": self.server}
        self.server.scheduled.append({"id": 901, "workoutId": 100, "date": "2026-12-30"})
        self.server.scheduled.append({"id": 902, "workoutId": 101, "date": "2027-01-02"})
        items = garmin_client.get_garmin_scheduled_workouts(adapter, "2026-12-28", "2027-01-04")
        self.assertEqual(len(items), 2)
        paths = [p for m, p, _ in self.server.calls if m == "GET" and p.startswith("/calendar-service/year/")]
        self.assertIn("/calendar-service/year/2026/month/11", paths)
        self.assertIn("/calendar-service/year/2027/month/0", paths)

    def test_20_readonly_duplicate_audit_detects_duplicates_without_writes(self):
        adapter = {"kind": "garth", "client": self.server}
        w_payload = garmin_client._build_garmin_connect_workout_json(_sample_run_workout(title="DupTest"))
        w1 = copy.deepcopy(w_payload); w1["workoutId"] = 501
        w2 = copy.deepcopy(w_payload); w2["workoutId"] = 502
        self.server.workouts.extend([w1, w2])
        self.server.scheduled.extend([
            {"id": 601, "workoutId": 501, "date": "2026-12-01"},
            {"id": 602, "workoutId": 501, "date": "2026-12-01"},
        ])
        with patch.object(database, "_use_postgres", return_value=False):
            report = garmin_client.audit_garmin_duplicates_readonly(adapter=adapter, days_window=365)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(len(report["duplicate_templates"]), 1)
        self.assertEqual(len(report["duplicate_schedules"]), 1)
        self.assertEqual(self.server.count_calls("POST", "/"), 0)
        self.assertEqual(self.server.count_calls("PUT", "/"), 0)

    def test_21_long_operation_exceeding_ttl_renews_lease_and_succeeds(self):
        import time as _time
        w = _sample_run_workout(title="Long Garmin Op", fecha="2026-12-18", local_id="sess_long_ttl")

        def slow_post(payload):
            _time.sleep(0.45)  # Exceeds lock_ttl_sec=0.25, kept alive by renew_interval_sec=0.06

        self.server.post_workout_hook = slow_post
        r1 = self._run_sync(w, reconcile_delay_sec=0, lock_ttl_sec=0.25, renew_interval_sec=0.06)
        self.assertEqual(r1["upload_status"], "uploaded")
        self.assertEqual(r1["schedule_status"], "scheduled")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_22_lock_lost_mid_operation_aborts_post_and_put(self):
        w = _sample_run_workout(title="Stolen Lock", fecha="2026-12-19", local_id="sess_stolen")

        # Steal lock during library GET (simulating TTL expiration + another instance claiming it)
        orig_connectapi = self.server.connectapi

        def steal_on_get(path, method="GET", json=None, params=None):
            res = orig_connectapi(path, method=method, json=json, params=params)
            if method == "GET" and path == "/workout-service/workouts":
                conn = database._get_conn()
                conn.execute(
                    "UPDATE garmin_workout_sync SET locked_by = ?, fence_token = fence_token + 1 WHERE local_session_id = ?",
                    ("other_vercel_instance_uuid", "sess_stolen"),
                )
                conn.commit()
                conn.close()
            return res

        with patch.object(self.server, "connectapi", side_effect=steal_on_get):
            r1 = self._run_sync(w, reconcile_delay_sec=0, lock_ttl_sec=30, renew_interval_sec=10)

        self.assertEqual(r1["status"], "lock_lost")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)
        self.assertEqual(self.server.count_calls("POST", "/workout-service/schedule/"), 0)

    def test_23_wrong_owner_or_stale_fence_cannot_release_renew_or_write(self):
        with patch.object(database, "_use_postgres", return_value=False):
            c1 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_fence", "fp_f", "ch_f",
                scheduled_date="2026-12-20", lock_ttl_sec=30,
            )
            self.assertTrue(c1["acquired"])
            owner1 = c1["owner_id"]
            fence1 = c1["fence_token"]

            # Wrong UUID owner cannot renew or release
            self.assertFalse(database.renew_garmin_sync_lock("aaron@test.com", "sess_fence", "wrong_uuid", fence1))
            self.assertFalse(database.release_garmin_sync_lock("aaron@test.com", "sess_fence", "wrong_uuid", fence1))

            # Stale fence_token cannot write state
            with self.assertRaises(database.GarminLockLostError):
                database.upsert_garmin_workout_sync(
                    "aaron@test.com", "sess_fence", "fp_f", "ch_f",
                    garmin_workout_id="999", upload_status="uploaded",
                    expected_owner_id=owner1, expected_fence_token=fence1 - 1,
                )

            # Correct owner + fence_token succeeds
            self.assertTrue(database.renew_garmin_sync_lock("aaron@test.com", "sess_fence", owner1, fence1))
            self.assertTrue(database.release_garmin_sync_lock("aaron@test.com", "sess_fence", owner1, fence1))

    def test_24_expired_lock_reclaimed_with_incremented_fence_token(self):
        with patch.object(database, "_use_postgres", return_value=False):
            c1 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_exp", "fp_e", "ch_e",
                scheduled_date="2026-12-21", lock_ttl_sec=30,
            )
            self.assertTrue(c1["acquired"])
            fence1 = c1["fence_token"]

            # Expire lock in DB
            conn = database._get_conn()
            conn.execute("UPDATE garmin_workout_sync SET locked_at = ? WHERE local_session_id = ?", ("2020-01-01T00:00:00", "sess_exp"))
            conn.commit()
            conn.close()

            # Second instance with different UUID reclaims with fence_token > fence1
            c2 = database.acquire_garmin_sync_checking(
                "aaron@test.com", "sess_exp", "fp_e", "ch_e",
                scheduled_date="2026-12-21", lock_ttl_sec=30,
            )
            self.assertTrue(c2["acquired"])
            self.assertNotEqual(c2["owner_id"], c1["owner_id"])
            self.assertGreater(c2["fence_token"], fence1)

            # Old owner can no longer renew or release
            self.assertFalse(database.renew_garmin_sync_lock("aaron@test.com", "sess_exp", c1["owner_id"], fence1))
            self.assertFalse(database.release_garmin_sync_lock("aaron@test.com", "sess_exp", c1["owner_id"], fence1))

    def test_25_independent_connections_concurrency_sqlite_and_optional_postgres(self):
        # Independent connections racing to acquire the distributed lock
        acquired_results = []
        barrier = threading.Barrier(2)

        def worker(tag):
            barrier.wait()
            with patch.object(database, "_use_postgres", return_value=False):
                res = database.acquire_garmin_sync_checking(
                    "aaron@test.com", "sess_pg_sim", "fp_p", "ch_p",
                    scheduled_date="2026-12-22", lock_ttl_sec=30,
                )
                acquired_results.append(res)

        t1 = threading.Thread(target=worker, args=("A",))
        t2 = threading.Thread(target=worker, args=("B",))
        t1.start(); t2.start()
        t1.join(timeout=5); t2.join(timeout=5)

        winners = [r for r in acquired_results if r["acquired"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len({r["owner_id"] for r in acquired_results}), 2)

        # If real PostgreSQL DATABASE_URL is configured, test real PG lock acquisition too
        if os.getenv("DATABASE_URL", "").strip():
            pg_res = database.acquire_garmin_sync_checking(
                "pg_test@aaronfit.local", "sess_pg_real_check", "fp_pg", "ch_pg",
                scheduled_date="2026-12-22", lock_ttl_sec=30,
            )
            self.assertTrue(pg_res["acquired"])
            database.release_garmin_sync_lock("pg_test@aaronfit.local", "sess_pg_real_check", pg_res["owner_id"], pg_res["fence_token"])

    def test_26_inflight_post_crash_leaves_unknown_and_instance_b_reconciles_without_second_post(self):
        w = _sample_run_workout(title="InFlight Crash", fecha="2026-12-23", local_id="sess_inflight")

        # Instance A sends POST, Garmin creates it, then A crashes/loses lock before saving workout_id
        class _SimulatedCrash(BaseException):
            pass

        def crash_after_garmin_receives(payload):
            with self.server.lock:
                self.server.next_wid += 1
                c = copy.deepcopy(payload)
                c["workoutId"] = self.server.next_wid
                self.server.workouts.append(c)
            raise _SimulatedCrash("Process killed mid-flight after Garmin received POST")

        self.server.post_workout_hook = crash_after_garmin_receives
        with self.assertRaises(_SimulatedCrash):
            self._run_sync(w, reconcile_delay_sec=0)

        # Verify DB already has write-ahead upload_status='unknown'
        rec = database.get_garmin_workout_sync("default", "sess_inflight")
        self.assertEqual(rec["upload_status"], "unknown")

        # Instance B runs next (without crashing) -> reconciles from library, ZERO second POST!
        self.server.post_workout_hook = None
        r_b = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r_b["upload_status"], "uploaded")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertEqual(r_b["schedule_status"], "scheduled")

    def test_27_heartbeat_exception_sets_lease_lost_and_stops(self):
        class _BrokenDb:
            def renew_garmin_sync_lock(self, *args, **kwargs):
                raise RuntimeError("DB connection dropped")

        hb = garmin_client._LockLeaseHeartbeat(_BrokenDb(), "acct", "sess", "owner1", 1, 0.02)
        hb.start()
        self.assertTrue(hb.lease_lost.wait(timeout=1.0))
        hb.stop()

    def test_28_crash_before_persisting_unknown_then_instance_b_syncs(self):
        w = _sample_run_workout(title="Crash PreUnknown", fecha="2026-12-24", local_id="sess_pre_unk")
        with patch.object(self.server, "connectapi", side_effect=RuntimeError("Crash during GET")):
            r1 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r1["status"], "error")
        rec = database.get_garmin_workout_sync("default", "sess_pre_unk")
        self.assertEqual(rec["upload_status"], "failed")
        r2 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r2["upload_status"], "uploaded")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_29_crash_after_unknown_before_post_never_auto_reposts(self):
        w = _sample_run_workout(title="Crash AfterUnknown", fecha="2026-12-24", local_id="sess_post_unk")
        fp = garmin_client.compute_workout_fingerprint(garmin_client._build_garmin_connect_workout_json(w))
        ch = garmin_client.compute_workout_content_hash(garmin_client._build_garmin_connect_workout_json(w))
        # Simulate Instance A persisted 'unknown' before POST and then died/lost lock
        with patch.object(database, "_use_postgres", return_value=False):
            database.upsert_garmin_workout_sync(
                "default", "sess_post_unk", fp, ch, scheduled_date="2026-12-24", upload_status="unknown"
            )
        # Instance B recovers record: absence in Garmin does NOT authorize POST!
        r_b = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r_b["status"], "needs_review")
        self.assertEqual(r_b["upload_status"], "needs_review")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)

    def test_30_and_31_and_32_crash_during_post_lost_response_and_slow_indexing(self):
        w = _sample_run_workout(title="Slow Index", fecha="2026-12-25", local_id="sess_slow_idx")
        self.server.post_workout_hook = lambda p: (_ for _ in ()).throw(requests.Timeout("Response lost"))
        r1 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r1["status"], "unknown")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

        # Garmin indexes workout asynchronously later
        created = garmin_client._build_garmin_connect_workout_json(w)
        created["workoutId"] = 7070
        self.server.workouts.append(created)
        self.server.post_workout_hook = None
        r2 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r2["upload_status"], "uploaded")
        self.assertEqual(str(r2["workout_id"]), "7070")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_33_and_34_library_error_and_mid_pagination_failure_zero_post(self):
        w = _sample_run_workout(title="PagFail", fecha="2026-12-26", local_id="sess_pag_fail")
        for i in range(105):
            self.server.workouts.append({"workoutId": 3000 + i, "workoutName": f"W{i}", "sportType": {"sportTypeKey": "running"}, "workoutSegments": [{"workoutSteps": []}]})

        orig_connectapi = self.server.connectapi

        def fail_page_2(path, method="GET", json=None, params=None):
            if method == "GET" and path == "/workout-service/workouts" and int((params or {}).get("start", 0)) >= 100:
                raise requests.ConnectionError("Page 2 failed")
            return orig_connectapi(path, method=method, json=json, params=params)

        with patch.object(self.server, "connectapi", side_effect=fail_page_2):
            res = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(res["status"], "error")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 0)

    def test_35_calendar_incomplete_data_never_duplicates_schedule(self):
        adapter = {"kind": "garth", "client": self.server}
        with patch.object(
            self.server,
            "connectapi",
            return_value={"calendarItems": [{"itemType": "workout", "workoutId": None, "date": "2026-12-27"}, {"itemType": "workout", "workoutId": 42, "date": ""}]},
        ):
            items = garmin_client.get_garmin_scheduled_workouts(adapter, "2026-12-27", "2026-12-27")
        self.assertEqual(items, [])

    def test_36_and_37_concurrent_reconcile_and_lock_expiry_during_inflight_post(self):
        w = _sample_run_workout(title="Expire InFlight", fecha="2026-12-28", local_id="sess_exp_inflight")
        created = garmin_client._build_garmin_connect_workout_json(w)
        created["workoutId"] = 9191

        orig_connectapi = self.server.connectapi
        b_results = []

        def expire_during_post_and_run_b(path, method="GET", json=None, params=None):
            if method == "POST" and path == "/workout-service/workout":
                res = orig_connectapi(path, method=method, json=json, params=params)
                # A's lock expires in DB before A finishes
                conn = database._get_conn()
                conn.execute("UPDATE garmin_workout_sync SET locked_at = ? WHERE local_session_id = ?", ("2020-01-01T00:00:00", "sess_exp_inflight"))
                conn.commit()
                conn.close()
                # Instance B acquires lock and sees 'unknown' (from A's write-ahead), reconciles without 2nd POST
                chk_b = database.acquire_garmin_sync_checking("default", "sess_exp_inflight", "fp", "ch", scheduled_date="2026-12-28", lock_ttl_sec=30)
                b_results.append(chk_b["acquired"])
                return res
            return orig_connectapi(path, method=method, json=json, params=params)

        with patch.object(self.server, "connectapi", side_effect=expire_during_post_and_run_b):
            r_a = self._run_sync(w, reconcile_delay_sec=0, lock_ttl_sec=30, renew_interval_sec=10)

        self.assertEqual(b_results, [True])
        # A's late state write was rejected by fencing token -> lock_lost!
        self.assertEqual(r_a["status"], "lock_lost")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

    def test_38_ambiguous_http_500_and_chunked_encoding_stay_unknown_without_repost(self):
        w = _sample_run_workout(title="Ambiguous 500", fecha="2026-12-29", local_id="sess_amb_500")
        resp_500 = requests.Response()
        resp_500.status_code = 500
        err_500 = requests.HTTPError("500 Internal Server Error", response=resp_500)
        self.server.post_workout_hook = lambda p: (_ for _ in ()).throw(err_500)
        r1 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r1["status"], "unknown")
        self.assertEqual(r1["upload_status"], "unknown")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)

        # Next sync with ChunkedEncodingError / missing in Garmin still does not re-POST
        r2 = self._run_sync(w, reconcile_delay_sec=0)
        self.assertEqual(r2["status"], "needs_review")
        self.assertEqual(self.server.count_calls("POST", "/workout-service/workout"), 1)
        self.assertTrue(garmin_client._is_timeout_or_ambiguous_error(requests.exceptions.ChunkedEncodingError("IncompleteRead")))

    def test_39_content_hash_ignores_server_step_ids_and_preserves_training_attrs(self):
        w = _sample_run_workout(title="Hash Norm", duration_min=30, fecha="2026-12-30", local_id="sess_hn")
        local_payload = garmin_client._build_garmin_connect_workout_json(w)
        server_payload = copy.deepcopy(local_payload)
        server_payload["workoutId"] = 5555
        server_payload["createdDate"] = "2026-12-01T00:00:00Z"
        for idx, st in enumerate(server_payload["workoutSegments"][0]["workoutSteps"], start=1):
            st["stepId"] = 9000 + idx
            st["childStepId"] = 8000 + idx

        self.assertEqual(
            garmin_client.compute_workout_content_hash(local_payload),
            garmin_client.compute_workout_content_hash(server_payload),
        )
        # Changing step duration or description MUST change content_hash
        modified_payload = copy.deepcopy(server_payload)
        modified_payload["workoutSegments"][0]["workoutSteps"][1]["endConditionValue"] = 2400.0
        self.assertNotEqual(
            garmin_client.compute_workout_content_hash(local_payload),
            garmin_client.compute_workout_content_hash(modified_payload),
        )


if __name__ == "__main__":
    unittest.main()
