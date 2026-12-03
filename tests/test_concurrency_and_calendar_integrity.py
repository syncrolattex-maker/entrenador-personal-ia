import copy
import dataclasses
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

import adaptive_history
import adaptive_plan
import adaptive_rules
import adaptive_service
import database
import main


def _sample_ctx(tsb: float = -16.0):
    return {
        "schema_version": "gemini_coach_context_v1",
        "reference_date": date.today().isoformat(),
        "carga_y_recuperacion": {
            "disponible": True,
            "sample_quality": "ok",
            "ctl": 42.0,
            "atl": 58.0,
            "tsb": tsb,
        },
        "eficiencia_aerobica": {"status": "ok", "comparable": True, "ef_change_pct": -1.2},
        "sueno_y_bienestar": {"sleep_hours": 6.2, "resting_hr": 55, "hrv_ms": 40},
    }


def _sample_decision(delta_pct: float = -12.0):
    return adaptive_rules.AdaptiveDecision(
        rules_version="adaptive_rules_v1",
        reference_date=date.today().isoformat(),
        triggered_rule_id="R2_FATIGUE_DELOAD",
        allowed_action="REDUCE_VOLUME",
        recommended_volume_delta_pct=delta_pct,
        confidence="media",
        reasons=["Fatiga acumulada detectada."],
        evidences=["TSB -16.0"],
        limitations=[],
        bounds=adaptive_rules.ActionBounds(
            min_volume_delta_pct=-20.0,
            max_volume_delta_pct=0.0,
            allow_high_intensity=False,
            max_quality_sessions_per_week=1,
            require_rpe_only=False,
        ),
        abstained=False,
        abstention_reason=None,
    )


def _sample_week_plan(w_start: str):
    days = []
    specs = [
        ("Lunes", "Fuerza", "Fuerza Express", 30, 0.0, False, False),
        ("Martes", "Carrera", "Rodaje 10 km", 55, 10.0, False, False),
        ("Miércoles", "Descanso", "Descanso Total", 0, 0.0, False, False),
        ("Jueves", "Carrera", "Tempo 8 km", 45, 8.0, False, False),
        ("Viernes", "Carrera", "Rodaje 6 km", 35, 6.0, True, False),
        ("Sábado", "Carrera Objetivo", "10K Valencia", 50, 10.0, False, False),
        ("Domingo", "Carrera", "Recuperación 5 km", 30, 5.0, False, True),
    ]
    for idx, (dia, tipo, titulo, dur, dist, comp, canc) in enumerate(specs):
        f = (date.fromisoformat(w_start) + timedelta(days=idx)).isoformat()
        days.append({
            "fecha": f,
            "dia": dia,
            "tipo": tipo,
            "titulo": titulo,
            "duracion_min": dur,
            "distancia_km": dist,
            "zona_objetivo": "Z2",
            "completado": comp,
            "cancelado": canc,
        })
    return {"semana_inicio": w_start, "dias": days}


class TestConcurrencyAndCalendarIntegritySQLite(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "conc_664b.db")
        self._orig_get_conn = database._get_conn
        database._get_conn = lambda: sqlite3.connect(self._db_path)
        database._DB_INITIALIZED = False
        database.init_db()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_GARMIN_READONLY": "1",
                "AARONFIT_SESSION_SECRET": "conc-664b-secret",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "conc-664b-pass",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        database._get_conn = self._orig_get_conn
        database._DB_INITIALIZED = False
        self._tmp.cleanup()

    def _login_client(self):
        c = TestClient(main.app)
        lr = c.post("/api/auth/login", json={"username": "aaron", "password": "conc-664b-pass"})
        self.assertEqual(lr.status_code, 200)
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        return c

    def test_01_02_03_idempotency_recovery_and_single_created_event(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _sample_week_plan(w_start)
        ctx = _sample_ctx()
        dec = _sample_decision(-12.0)
        prop = adaptive_plan.build_adaptive_proposal(plan, dec, context_v1=ctx, athlete_id="aaron")

        s1 = adaptive_history.save_adaptive_proposal(prop)
        s2 = adaptive_history.save_adaptive_proposal(prop)
        self.assertFalse(s1["deduplicated"])
        self.assertTrue(s2["deduplicated"])
        self.assertEqual(s1["proposal_uuid"], s2["proposal_uuid"])

        events = adaptive_history.get_proposal_events(prop["proposal_uuid"], athlete_id="aaron")
        created_events = [e for e in events if e["event_type"] == "created"]
        self.assertEqual(len(created_events), 1)

    def test_02b_pg_repeatable_read_recovery_and_bounded_failure(self):
        # Simulates PostgreSQL rowcount == 0 where outer snapshot returns [] (REPEATABLE READ)
        # and bounded _acquire_raw_conn recovers the winning row without outer rollback.
        winning_row = {
            "proposal_uuid": "aaaa1111-1111-4111-8111-111111111111",
            "idempotency_key": "idem-rr-test",
            "athlete_id": "aaron",
            "week_start": "2026-12-01",
            "status": "proposed",
            "applicable": 1,
            "triggered_rule_id": "R2_FATIGUE_DELOAD",
            "rules_version": "adaptive_rules_v1",
            "source_data_hash": "h1",
            "original_plan_hash": "p1",
            "original_plan_json": "{}",
            "proposed_plan_json": "{}",
            "diffs_json": "[]",
            "decision_json": "{}",
            "evidences_json": "[]",
            "limitations_json": "[]",
            "confidence_level": "media",
            "volume_delta_pct": -10.0,
            "explanation_json": None,
            "explanation_source_mode": None,
            "created_at": "2026-12-03T00:00:00Z",
            "updated_at": "2026-12-03T00:00:00Z",
        }

        class FakeCur:
            def __init__(self, rows_seq):
                self.rows_seq = list(rows_seq)
                self.rowcount = 0
                self.description = [(k,) for k in winning_row.keys()]

            def execute(self, sql, params=None):
                if sql.strip().upper().startswith("INSERT"):
                    self.rowcount = 0

            def fetchall(self):
                return self.rows_seq.pop(0) if self.rows_seq else []

        class FakeConn:
            def __init__(self, rows_seq):
                self._cur = FakeCur(rows_seq)
                self.committed = 0
                self.rolled_back = 0

            def cursor(self):
                return self._cur

            def commit(self):
                self.committed += 1

            def rollback(self):
                self.rolled_back += 1

            def close(self):
                pass

        outer_conn = FakeConn([[], []])  # initial SELECT empty, same-snapshot SELECT empty
        fresh_conn = FakeConn([[tuple(winning_row.values())]])  # fresh snapshot sees winning row

        prop = {
            "proposal_uuid": "bbbb2222-2222-4222-8222-222222222222",
            "idempotency_key": "idem-rr-test",
            "athlete_id": "aaron",
            "week_start": "2026-12-01",
            "status": "proposed",
            "applicable": True,
            "triggered_rule_id": "R2_FATIGUE_DELOAD",
            "rules_version": "adaptive_rules_v1",
            "source_data_hash": "h1",
            "original_plan_hash": "p1",
            "original_plan": {},
            "proposed_plan": {},
            "diffs": [],
            "decision": {},
            "evidences": [],
            "limitations": [],
            "confidence_level": "media",
            "volume_delta_pct": -10.0,
        }

        with patch.object(database, "_get_conn", return_value=outer_conn), \
             patch.object(database, "_ph", return_value="%s"), \
             patch.object(database, "_acquire_raw_conn", return_value=(fresh_conn, False, lambda c: None)):
            res = adaptive_history.save_adaptive_proposal(prop)
            self.assertTrue(res["deduplicated"])
            self.assertEqual(res["proposal_uuid"], winning_row["proposal_uuid"])
            self.assertEqual(outer_conn.rolled_back, 0)

        # Bounded failure if row never appears after 3 retries
        outer_empty = FakeConn([[], []])
        fresh_empty = FakeConn([[]])
        with patch.object(database, "_get_conn", return_value=outer_empty), \
             patch.object(database, "_ph", return_value="%s"), \
             patch.object(database, "_acquire_raw_conn", return_value=(fresh_empty, False, lambda c: None)), \
             patch("time.sleep"):
            with self.assertRaises(adaptive_history.AdaptiveProposalConflictError):
                adaptive_history.save_adaptive_proposal(prop)

    def test_04_05_06_07_two_proposals_same_plan_no_lost_update_and_reapply_blocked(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _sample_week_plan(w_start)
        database.set_setting("locked_weekly_plan", json.dumps(plan))
        ctx = _sample_ctx()
        dec_a = _sample_decision(-12.0)
        dec_b = _sample_decision(-18.0)

        prop_a = adaptive_plan.build_adaptive_proposal(plan, dec_a, context_v1=ctx, athlete_id="aaron")
        prop_b = adaptive_plan.build_adaptive_proposal(plan, dec_b, context_v1=ctx, athlete_id="aaron")
        adaptive_history.save_adaptive_proposal(prop_a)
        adaptive_history.save_adaptive_proposal(prop_b)

        pid_a = prop_a["proposal_uuid"]
        pid_b = prop_b["proposal_uuid"]
        self.assertNotEqual(pid_a, pid_b)
        self.assertEqual(prop_a["original_plan_hash"], prop_b["original_plan_hash"])

        adaptive_history.accept_adaptive_proposal(
            pid_a,
            athlete_id="aaron",
            current_original_plan_hash=prop_a["original_plan_hash"],
            current_source_data_hash=prop_a["source_data_hash"],
        )
        adaptive_history.accept_adaptive_proposal(
            pid_b,
            athlete_id="aaron",
            current_original_plan_hash=prop_b["original_plan_hash"],
            current_source_data_hash=prop_b["source_data_hash"],
        )

        # Apply A succeeds
        res_a = adaptive_history.apply_adaptive_proposal(
            pid_a,
            athlete_id="aaron",
            current_source_data_hash=prop_a["source_data_hash"],
        )
        self.assertTrue(res_a["applied"])
        plan_after_a = json.loads(database.get_setting("locked_weekly_plan"))

        # Re-apply A blocked (409 / Conflict)
        with self.assertRaises(adaptive_history.AdaptiveProposalConflictError):
            adaptive_history.apply_adaptive_proposal(
                pid_a,
                athlete_id="aaron",
                current_source_data_hash=prop_a["source_data_hash"],
            )

        # Apply B (same initial original_plan_hash) MUST be blocked and MUST NOT overwrite A
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_history.apply_adaptive_proposal(
                pid_b,
                athlete_id="aaron",
                current_source_data_hash=prop_b["source_data_hash"],
            )
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), plan_after_a)

    def test_08_rollback_on_calendar_update_failure(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _sample_week_plan(w_start)
        database.set_setting("locked_weekly_plan", json.dumps(plan))
        ctx = _sample_ctx()
        dec = _sample_decision(-12.0)
        prop = adaptive_plan.build_adaptive_proposal(plan, dec, context_v1=ctx, athlete_id="aaron")
        adaptive_history.save_adaptive_proposal(prop)
        pid = prop["proposal_uuid"]
        adaptive_history.accept_adaptive_proposal(
            pid,
            athlete_id="aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )

        real_conn = database._get_conn()

        class FailingCalendarConn:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                inner_cur = self._inner.cursor()

                class CurWrap:
                    def __getattr__(self, name):
                        return getattr(inner_cur, name)

                    def execute(self, sql, params=None):
                        if "UPDATE app_settings SET value =" in sql:
                            raise sqlite3.OperationalError("Simulated write failure on app_settings")
                        return inner_cur.execute(sql) if params is None else inner_cur.execute(sql, params)

                return CurWrap()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with patch.object(database, "_get_conn", return_value=FailingCalendarConn(real_conn)):
            with self.assertRaises(sqlite3.OperationalError):
                adaptive_history.apply_adaptive_proposal(
                    pid,
                    athlete_id="aaron",
                    current_source_data_hash=prop["source_data_hash"],
                )

        # Calendar and proposal status remain untouched ('accepted')
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), plan)
        row = adaptive_history.get_adaptive_proposal(pid, athlete_id="aaron")
        self.assertEqual(row["status"], "accepted")
        applied_evs = [e for e in adaptive_history.get_proposal_events(pid) if e["event_type"] == "applied"]
        self.assertEqual(applied_evs, [])

    def test_09_10_cancel_day_preserves_other_days_and_protected_sessions_untouched(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _sample_week_plan(w_start)
        database.set_setting("locked_weekly_plan", json.dumps(plan))
        ctx = _sample_ctx()
        dec = _sample_decision(-12.0)

        prop = adaptive_plan.build_adaptive_proposal(plan, dec, context_v1=ctx, athlete_id="aaron")
        adaptive_history.save_adaptive_proposal(prop)
        pid = prop["proposal_uuid"]
        adaptive_history.accept_adaptive_proposal(
            pid,
            athlete_id="aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )

        # Protected sessions (Descanso idx=2, Completado idx=4, Carrera Objetivo idx=5, Cancelado idx=6) are never in diffs
        diff_dates = {d["fecha"] for d in prop["diffs"]}
        for protected_idx in (2, 4, 5, 6):
            self.assertNotIn(plan["dias"][protected_idx]["fecha"], diff_dates)

        # Cancel Tuesday via API -> updates locked_weekly_plan atomically without touching other days
        c = self._login_client()
        tuesday_date = plan["dias"][1]["fecha"]
        with patch.object(main, "get_intervals_history", return_value=[]):
            r_cancel = c.post("/api/training/cancel-day", json={"fecha": tuesday_date, "cancel": True})
        self.assertEqual(r_cancel.status_code, 200)

        after_cancel = json.loads(database.get_setting("locked_weekly_plan"))
        self.assertTrue(after_cancel["dias"][1]["cancelado"])
        self.assertEqual(after_cancel["dias"][3]["titulo"], "Tempo 8 km")
        self.assertEqual(after_cancel["dias"][5]["tipo"], "Carrera Objetivo")

        # Now applying the prior accepted proposal MUST be blocked (plan hash changed!)
        with patch.object(adaptive_service, "_load_context_v1_from_db", return_value=ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=dec):
            r_apply = c.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True})
        self.assertEqual(r_apply.status_code, 409)

        # Cancel a second day and verify cancelled_plan_dates preserves both dates atomically
        thursday_date = plan["dias"][3]["fecha"]
        with patch.object(main, "get_intervals_history", return_value=[]):
            r_cancel_2 = c.post("/api/training/cancel-day", json={"fecha": thursday_date, "cancel": True})
        self.assertEqual(r_cancel_2.status_code, 200)
        cancelled_dates = json.loads(database.get_setting("cancelled_plan_dates"))
        self.assertIn(tuesday_date, cancelled_dates)
        self.assertIn(thursday_date, cancelled_dates)
