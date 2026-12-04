"""
Tests for Phase 6.7.1 — Autonomous Coach Analysis Engine.
Uses real temporary SQLite DB, mocked Garmin/Gemini external calls,
and verifies idempotency, concurrency protection, context loading,
non-blocking endpoint triggers, and safety guarantees.
"""
import copy
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import adaptive_coach
import adaptive_history
import adaptive_service
import auth
import database
import garmin_client
import main
import wellness_engine
from tests.test_adaptive_plan import _sample_weekly_plan


def _current_week_plan():
    plan = _sample_weekly_plan()
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    plan["semana_inicio"] = monday.isoformat()
    plan["semana_fin"] = (monday + timedelta(days=6)).isoformat()
    for idx, d in enumerate(plan["dias"]):
        d["fecha"] = (monday + timedelta(days=idx)).isoformat()
    return plan


def _seed_activities(days_ago_list=None):
    acts = []
    today = date.today()
    cur_monday = today - timedelta(days=today.weekday())
    if days_ago_list is None:
        # 1 activity yesterday + 3 completed weeks prior to cur_monday (2 sessions each)
        dates = [
            today - timedelta(days=1),
            cur_monday - timedelta(days=2),
            cur_monday - timedelta(days=4),
            cur_monday - timedelta(days=9),
            cur_monday - timedelta(days=11),
            cur_monday - timedelta(days=16),
            cur_monday - timedelta(days=18),
        ]
    else:
        dates = [today - timedelta(days=d_ago) for d_ago in days_ago_list]
    for idx, d in enumerate(dates):
        dt = d.isoformat()
        acts.append({
            "id": f"garmin_auto_{idx}_{dt}",
            "nombre": f"Rodaje {idx}",
            "tipo": "Carrera",
            "fecha": f"{dt}T08:00:00",
            "distancia_km": 10.0,
            "duracion_min": 50.0,
            "frecuencia_cardiaca_media": 145,
            "frecuencia_cardiaca_max": 165,
            "desnivel_m": 50.0,
            "fuente": "Garmin Connect",
        })
    database.upsert_activities(acts)


def _seed_wellness(days_count=7, body_battery=75, hrv_status="BALANCED"):
    today = date.today()
    records = []
    for i in range(days_count):
        d_str = (today - timedelta(days=i)).isoformat()
        records.append({
            "date": d_str,
            "source": "garmin",
            "sleep_seconds": 27000,
            "sleep_score": 82,
            "resting_hr": 52,
            "hrv_ms": 58.0,
            "hrv_status": hrv_status,
            "body_battery_max": body_battery,
            "body_battery_min": 30,
            "body_battery_charged": 45,
            "body_battery_drained": 40,
            "steps": 9500,
            "stress_avg": 26,
            "readiness_score": 78,
        })
    database.upsert_daily_wellness(records)


class TestAutonomousCoach(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "AARONFIT_SESSION_SECRET",
                "AARONFIT_AUTH_USERNAME",
                "AARONFIT_AUTH_PASSWORD_HASH",
                "AARONFIT_ALLOWED_ORIGINS",
                "AARONFIT_GARMIN_READONLY",
            )
        }

        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_autonomous.db"
        database._DB_INITIALIZED = False
        database.init_db()

        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-autonomous-coach-671"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("TestPass671!")
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://testserver"
        os.environ["AARONFIT_GARMIN_READONLY"] = "1"

        self.plan = _current_week_plan()
        database.set_setting("locked_weekly_plan", json.dumps(self.plan, ensure_ascii=False))
        database.set_setting(
            "aaron_plan_state",
            json.dumps({
                "carrera_objetivo": {
                    "nombre": "Media Maratón Madrid",
                    "fecha": (date.today() + timedelta(days=45)).isoformat(),
                    "distancia_km": 21.1,
                    "activo": True,
                }
            }, ensure_ascii=False),
        )
        database.set_setting("training_plan_type", "21k")
        database.set_setting("goal_run_km", "32.5")
        database.set_setting("goal_bike_km", "40.0")
        database.set_setting("goal_strength_sessions", "2")

        # Seed 3 consecutive weeks of running + 1 activity yesterday + 7 days of wellness
        _seed_activities()
        _seed_wellness(7)

        self.client = TestClient(main.app)
        resp = self.client.post("/api/auth/login", json={"username": "aaron", "password": "TestPass671!"})
        self.assertEqual(resp.status_code, 200)
        self.csrf_token = resp.cookies.get(auth.CSRF_COOKIE_NAME)

    def tearDown(self):
        self.client.close()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmpdir.cleanup()

    def test_context_loads_real_plan_state_goals_and_build_weeks(self):
        ctx = adaptive_service._load_context_v1_from_db("aaron", date.today())
        perfil = ctx.get("perfil_y_objetivos", {})
        self.assertEqual(perfil.get("carrera_objetivo", {}).get("nombre"), "Media Maratón Madrid")
        goals = perfil.get("objetivos_semanales", {})
        self.assertEqual(goals.get("plan_type"), "21k")
        self.assertAlmostEqual(float(goals.get("goal_run_km", 0)), 32.5)
        self.assertAlmostEqual(float(goals.get("goal_bike_km", 0)), 40.0)
        self.assertEqual(int(goals.get("goal_strength_sessions", 0)), 2)

        build_weeks, days_idle = adaptive_service._resolve_rules_inputs(None, None, None, date.today())
        self.assertGreaterEqual(build_weeks, 2)
        self.assertEqual(days_idle, 1)

    def test_maybe_run_autonomous_coach_idempotent_and_no_duplicate_gemini(self):
        gemini_calls = []

        def _fake_explain(proposal, **kwargs):
            if kwargs.get("use_gemini"):
                gemini_calls.append(proposal.get("proposal_uuid"))
            return {
                "summary": "Ajuste autónomo de carga.",
                "why_now": "Datos reales recientes.",
                "what_changes": "Mantiene progresión segura.",
                "what_stays_the_same": "Sesiones base.",
                "safety_note": "Solo propuesta, no aplicada.",
                "source_mode": "gemini_test_mock" if kwargs.get("use_gemini") else "deterministic",
                "cache_hit": False,
            }

        with patch.object(adaptive_coach, "explain_adaptive_proposal", side_effect=_fake_explain):
            r1 = adaptive_service.maybe_run_autonomous_coach("garmin_sync", athlete_id="aaron", use_gemini=True)
            self.assertEqual(r1["status"], "executed")
            self.assertEqual(len(gemini_calls), 1)

            # Second call with identical data must skip without creating proposal or calling Gemini
            r2 = adaptive_service.maybe_run_autonomous_coach("wellness_sync", athlete_id="aaron", use_gemini=True)
            self.assertEqual(r2["status"], "skipped_no_change")
            self.assertEqual(len(gemini_calls), 1)

        runs = adaptive_history.list_autonomous_runs(athlete_id="aaron", limit=10)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "completed")
        self.assertEqual(runs[0]["trigger_source"], "garmin_sync")

        # locked_weekly_plan must remain untouched
        stored_plan = json.loads(database.get_setting("locked_weekly_plan"))
        self.assertEqual(stored_plan, self.plan)

    def test_concurrent_claims_allow_only_one_execution(self):
        with patch.object(
            adaptive_coach,
            "explain_adaptive_proposal",
            return_value={
                "summary": "OK",
                "why_now": "OK",
                "what_changes": "OK",
                "what_stays_the_same": "OK",
                "safety_note": "OK",
                "source_mode": "deterministic",
                "cache_hit": False,
            },
        ):
            def _run_one(idx):
                return adaptive_service.maybe_run_autonomous_coach(
                    f"concurrent_{idx}",
                    athlete_id="aaron",
                    use_gemini=False,
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_run_one, range(4)))

        executed = [r for r in results if r["status"] == "executed"]
        skipped = [r for r in results if r["status"] in ("skipped_no_change", "skipped_duplicate_run")]
        self.assertEqual(len(executed), 1)
        self.assertEqual(len(skipped), 3)

    def test_hash_change_triggers_new_evaluation_and_accept_apply_work(self):
        with patch.object(
            adaptive_coach,
            "explain_adaptive_proposal",
            return_value={
                "summary": "OK",
                "why_now": "OK",
                "what_changes": "OK",
                "what_stays_the_same": "OK",
                "safety_note": "OK",
                "source_mode": "deterministic",
                "cache_hit": False,
            },
        ):
            r1 = adaptive_service.maybe_run_autonomous_coach("garmin_sync", athlete_id="aaron", use_gemini=False)
            self.assertEqual(r1["status"], "executed")

            # Change goal_run_km -> context hash changes -> new autonomous evaluation runs
            database.set_setting("goal_run_km", "42.0")
            r2 = adaptive_service.maybe_run_autonomous_coach("training_goals_updated", athlete_id="aaron", use_gemini=False)
            self.assertEqual(r2["status"], "executed")
            self.assertNotEqual(r1["source_data_hash"], r2["source_data_hash"])

            # Verify accept + apply work with context_v1=None (hashes match!)
            if r2["applicable"]:
                accepted = adaptive_service.accept_proposal(r2["proposal_uuid"], athlete_id="aaron")
                self.assertEqual(accepted["status"], "accepted")
                applied = adaptive_service.apply_proposal(r2["proposal_uuid"], athlete_id="aaron")
                self.assertTrue(applied["applied"])
                self.assertEqual(applied["proposal"]["status"], "applied")

    def test_failure_releases_dedup_lock_and_records_audit(self):
        with patch.object(adaptive_service, "run_adaptive_coach_cycle", side_effect=RuntimeError("boom")):
            r_err = adaptive_service.maybe_run_autonomous_coach("garmin_sync", athlete_id="aaron", use_gemini=False)
            self.assertEqual(r_err["status"], "error")

        runs = adaptive_history.list_autonomous_runs(athlete_id="aaron", limit=5)
        self.assertEqual(runs[0]["status"], "failed")

        # Retry with working cycle should succeed because dedup lock was released on failure
        with patch.object(
            adaptive_coach,
            "explain_adaptive_proposal",
            return_value={
                "summary": "OK",
                "why_now": "OK",
                "what_changes": "OK",
                "what_stays_the_same": "OK",
                "safety_note": "OK",
                "source_mode": "deterministic",
                "cache_hit": False,
            },
        ):
            r_ok = adaptive_service.maybe_run_autonomous_coach("garmin_sync", athlete_id="aaron", use_gemini=False)
            self.assertEqual(r_ok["status"], "executed")

    def test_endpoint_triggers_and_get_active_no_gemini(self):
        triggered = []

        def _fake_trigger(source, athlete_id="aaron", *, use_gemini=True):
            triggered.append((source, athlete_id, use_gemini))

        with patch.object(main, "_trigger_autonomous_coach_safe", side_effect=_fake_trigger), \
             patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(garmin_client, "sync_garmin_incremental", return_value=[]), \
             patch.object(garmin_client, "get_garmin_wellness", return_value={}), \
             patch.object(garmin_client, "get_garmin_athlete_profile", return_value={}), \
             patch.object(wellness_engine, "sync_wellness_range", return_value={"days_synced": 0}):
            # No new activities and no new wellness -> must NOT trigger
            res_empty = self.client.get("/api/garmin/sync")
            self.assertEqual(res_empty.status_code, 200)
            self.assertEqual(triggered, [])

        with patch.object(main, "_trigger_autonomous_coach_safe", side_effect=_fake_trigger), \
             patch.object(wellness_engine, "sync_wellness_range", return_value={"days_synced": 2}):
            res_w = self.client.post(
                "/api/wellness/sync",
                json={"days": 7, "force": False},
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(res_w.status_code, 200)
            self.assertIn(("wellness_sync", "aaron", True), triggered)

        triggered.clear()
        with patch.object(main, "_trigger_autonomous_coach_safe", side_effect=_fake_trigger):
            res_g = self.client.post(
                "/api/training/goals",
                json={"plan_type": "10k", "goal_run_km": 28.0, "goal_bike_km": 20.0, "goal_strength_sessions": 2},
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(res_g.status_code, 200)
            self.assertIn(("training_goals_updated", "aaron", True), triggered)

        # GET /api/coach/adaptive/active must be pure read-only (zero evaluation side effects)
        gemini_called = []
        with patch.object(
            adaptive_coach,
            "explain_adaptive_proposal",
            side_effect=lambda *a, **kw: (
                gemini_called.append(kw.get("use_gemini")),
                {
                    "summary": "Init",
                    "why_now": "Init",
                    "what_changes": "Init",
                    "what_stays_the_same": "Init",
                    "safety_note": "Init",
                    "source_mode": "deterministic",
                    "cache_hit": False,
                },
            )[1],
        ):
            r_act1 = self.client.get("/api/coach/adaptive/active")
            self.assertEqual(r_act1.status_code, 200)
            self.assertEqual(gemini_called, [])
            self.assertIsNone(r_act1.json().get("active_recommendation"))

            # Explicit POST system trigger runs deterministic evaluation once
            r_trig1 = self.client.post(
                "/api/coach/adaptive/autonomous/trigger",
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(r_trig1.status_code, 200)
            self.assertEqual(r_trig1.json()["autonomous_run"]["status"], "executed")
            self.assertEqual(gemini_called, [False])

            # Second explicit POST trigger is idempotent (skips without re-evaluating)
            r_trig2 = self.client.post(
                "/api/coach/adaptive/autonomous/trigger",
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(r_trig2.status_code, 200)
            self.assertEqual(r_trig2.json()["autonomous_run"]["status"], "skipped_no_change")
            self.assertEqual(len(gemini_called), 1)

            # GET /api/coach/adaptive/active now returns the persisted recommendation without side effects
            r_act2 = self.client.get("/api/coach/adaptive/active")
            self.assertEqual(r_act2.status_code, 200)
            self.assertEqual(len(gemini_called), 1)

    def test_stale_running_lock_is_recovered_and_active_lock_blocks(self):
        # 1. Fresh active 'running' claim blocks a concurrent caller
        c1 = adaptive_history.claim_autonomous_run(
            athlete_id="aaron",
            trigger_source="test_active",
            week_start=self.plan["semana_inicio"],
            source_data_hash="hash_s1",
            original_plan_hash="hash_p1",
            stale_after_seconds=180,
        )
        self.assertTrue(c1["claimed"])
        c2 = adaptive_history.claim_autonomous_run(
            athlete_id="aaron",
            trigger_source="test_concurrent",
            week_start=self.plan["semana_inicio"],
            source_data_hash="hash_s1",
            original_plan_hash="hash_p1",
            stale_after_seconds=180,
        )
        self.assertFalse(c2["claimed"])
        self.assertEqual(c2["existing_status"], "running")

        # 2. Age the running row by 10 minutes -> next claim recovers stale lock & succeeds
        old_ts = (datetime.utcnow() - timedelta(minutes=10)).isoformat()
        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute(
            "UPDATE adaptive_coach_runs SET created_at = ?, updated_at = ? WHERE run_uuid = ?",
            (old_ts, old_ts, c1["run_uuid"]),
        )
        conn.commit()
        conn.close()

        c3 = adaptive_history.claim_autonomous_run(
            athlete_id="aaron",
            trigger_source="test_recovery",
            week_start=self.plan["semana_inicio"],
            source_data_hash="hash_s1",
            original_plan_hash="hash_p1",
            stale_after_seconds=180,
        )
        self.assertTrue(c3["claimed"])
        self.assertNotEqual(c3["run_uuid"], c1["run_uuid"])

        runs = adaptive_history.list_autonomous_runs(athlete_id="aaron", limit=10)
        old_row = next(r for r in runs if r["run_uuid"] == c1["run_uuid"])
        self.assertEqual(old_row["status"], "expired")
        self.assertEqual(old_row["reason"], "stale_lock_recovered")

        # 3. Bulk recovery helper recovers any remaining stale running rows
        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute(
            "UPDATE adaptive_coach_runs SET created_at = ?, updated_at = ? WHERE run_uuid = ?",
            (old_ts, old_ts, c3["run_uuid"]),
        )
        conn.commit()
        conn.close()
        recovered = adaptive_history.recover_stale_autonomous_runs(stale_after_seconds=180)
        self.assertEqual(recovered, 1)

    def test_security_invariants_sync_resilience_and_impersonation_guard(self):
        orig_plan_raw = database.get_setting("locked_weekly_plan")
        orig_race_raw = database.get_setting("aaron_plan_state")
        orig_run_km = database.get_setting("goal_run_km")

        # Coach error must NOT break main wellness sync
        with patch.object(adaptive_service, "maybe_run_autonomous_coach", side_effect=RuntimeError("coach_crash")), \
             patch.object(wellness_engine, "sync_wellness_range", return_value={"days_synced": 1}):
            res_w = self.client.post(
                "/api/wellness/sync",
                json={"days": 7, "force": True},
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(res_w.status_code, 200)

        # Impersonation rejected on explicit autonomous trigger
        res_imp = self.client.post(
            "/api/coach/adaptive/autonomous/trigger?athlete_id=other_athlete",
            headers={"X-CSRF-Token": self.csrf_token},
        )
        self.assertEqual(res_imp.status_code, 403)

        # Run autonomous coach -> never mutates locked_weekly_plan, goals, or applies proposals, and zero Garmin writes
        with patch.object(
            adaptive_coach,
            "explain_adaptive_proposal",
            return_value={
                "summary": "OK",
                "why_now": "OK",
                "what_changes": "OK",
                "what_stays_the_same": "OK",
                "safety_note": "OK",
                "source_mode": "deterministic",
                "cache_hit": False,
            },
        ), patch.object(garmin_client, "send_workout_to_garmin_watch", side_effect=AssertionError("No Garmin writes!")) as mock_send, \
           patch.object(garmin_client, "sync_workout_to_garmin_idempotent", side_effect=AssertionError("No Garmin writes!")) as mock_sync:
            r = adaptive_service.maybe_run_autonomous_coach("garmin_sync", athlete_id="aaron", use_gemini=False)
            self.assertEqual(r["status"], "executed")
            mock_send.assert_not_called()
            mock_sync.assert_not_called()

        self.assertEqual(database.get_setting("locked_weekly_plan"), orig_plan_raw)
        self.assertEqual(database.get_setting("aaron_plan_state"), orig_race_raw)
        self.assertEqual(database.get_setting("goal_run_km"), orig_run_km)
        if r.get("proposal_uuid"):
            p = adaptive_history.get_adaptive_proposal(r["proposal_uuid"], athlete_id="aaron")
            self.assertNotEqual(p["status"], "applied")


if __name__ == "__main__":
    unittest.main()
