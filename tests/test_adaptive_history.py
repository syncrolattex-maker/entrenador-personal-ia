"""
Unit tests for adaptive_history.py and database._ensure_adaptive_tables (Subphase 6.2).
Covers SQLite persistence, event history, idempotency, staleness invalidation,
transactional rollback, concurrency, and mocked PostgreSQL SQL compatibility.
"""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import adaptive_plan
import database
from adaptive_history import (
    AdaptiveProposalConflictError,
    AdaptiveProposalNotFoundError,
    AdaptiveProposalValidationError,
    accept_adaptive_proposal,
    apply_adaptive_proposal,
    get_active_adaptive_proposal,
    get_adaptive_proposal,
    get_proposal_events,
    invalidate_stale_proposals,
    list_adaptive_proposals,
    reject_adaptive_proposal,
    save_adaptive_proposal,
)
from adaptive_plan import build_adaptive_proposal
from adaptive_rules import ActionBounds, AdaptiveDecision, RULES_VERSION


def _sample_plan():
    return {
        "semana_inicio": "2026-11-30",
        "semana_fin": "2026-12-06",
        "plan_type": "Base",
        "locked": True,
        "objetivo_km_carrera": 30.0,
        "goals": [],
        "dias": [
            {
                "dia": "Lunes",
                "fecha": "2026-11-30",
                "es_hoy": False,
                "tipo": "Descanso",
                "titulo": "Descanso",
                "detalle": "Recuperación",
                "opcional": False,
                "duracion_min": 0,
                "distancia_km": 0.0,
                "zona_objetivo": "Z1",
                "completado": True,
                "cancelado": False,
            },
            {
                "dia": "Martes",
                "fecha": "2026-12-01",
                "es_hoy": False,
                "tipo": "Carrera",
                "titulo": "Rodaje Base",
                "detalle": "Ritmo cómodo",
                "opcional": False,
                "duracion_min": 45,
                "distancia_km": 8.0,
                "zona_objetivo": "Z2",
                "completado": False,
                "cancelado": False,
            },
            {
                "dia": "Jueves",
                "fecha": "2026-12-03",
                "es_hoy": True,
                "tipo": "Carrera",
                "titulo": "Tempo",
                "detalle": "20 min umbral",
                "opcional": False,
                "duracion_min": 45,
                "distancia_km": 8.5,
                "zona_objetivo": "Z4",
                "completado": False,
                "cancelado": False,
            },
        ],
    }


def _sample_decision(action="INCREASE_VOLUME_MODERATE", rule_id="R5_CONTROLLED_PROGRESSION"):
    return AdaptiveDecision(
        rules_version=RULES_VERSION,
        reference_date="2026-12-03",
        triggered_rule_id=rule_id,
        allowed_action=action,
        bounds=ActionBounds(
            max_volume_delta_pct=8.0,
            min_volume_delta_pct=0.0,
            allow_high_intensity=True,
            require_rpe_only=False,
            max_quality_sessions_per_week=2,
        ),
        abstained=False,
        abstention_reason=None,
        confidence="alta",
        reasons=["Carga estable y readiness favorable"],
        evidences=["ACWR=1.02"],
        limitations=[],
        recommended_volume_delta_pct=6.0,
    )


def _sample_context(ctx_hash="ctx_hash_1"):
    return {
        "schema_version": "GeminiCoachContextV1",
        "source_data_hash": ctx_hash,
        "reference_date": "2026-12-03",
        "athlete_profile": {"threshold_pace_sec_km": 285.0},
    }


class TestAdaptiveHistorySQLite(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_adaptive.db"
        database.DATABASE_URL = ""
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def test_13_sqlite_persistence_and_event_history(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_001"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        res = save_adaptive_proposal(proposal)
        self.assertFalse(res["deduplicated"])
        self.assertEqual(res["proposal_uuid"], proposal["proposal_uuid"])

        fetched = get_adaptive_proposal(proposal["proposal_uuid"], athlete_id="aaron")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["proposal_uuid"], proposal["proposal_uuid"])
        self.assertEqual(fetched["status"], "proposed")
        self.assertEqual(fetched["triggered_rule_id"], "R5_CONTROLLED_PROGRESSION")
        self.assertEqual(fetched["original_plan_hash"], proposal["original_plan_hash"])

        listed = list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["proposal_uuid"], proposal["proposal_uuid"])

        events = get_proposal_events(proposal["proposal_uuid"], athlete_id="aaron")
        self.assertGreaterEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "created")

    def test_14_idempotency_no_duplicate_proposals(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_dup"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        first = save_adaptive_proposal(proposal)
        second = save_adaptive_proposal(copy.deepcopy(proposal))

        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(first["proposal_uuid"], second["proposal_uuid"])

        listed = list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30")
        self.assertEqual(len(listed), 1)

    def test_15_invalidate_stale_proposals_on_context_or_plan_change(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_old"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        save_adaptive_proposal(proposal)

        # Same hashes -> 0 invalidated
        count_same = invalidate_stale_proposals(
            athlete_id="aaron",
            week_start="2026-11-30",
            current_original_plan_hash=proposal["original_plan_hash"],
            current_source_data_hash=proposal["source_data_hash"],
        )
        self.assertEqual(count_same, 0)

        # Context hash changed -> 1 invalidated
        count_changed = invalidate_stale_proposals(
            athlete_id="aaron",
            week_start="2026-11-30",
            current_original_plan_hash=proposal["original_plan_hash"],
            current_source_data_hash="ctx_new",
            new_status="invalid",
            reason="source_data_changed",
        )
        self.assertEqual(count_changed, 1)

        fetched = get_adaptive_proposal(proposal["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(fetched["status"], "invalid")
        # Invalidated proposal NEVER comes back as active
        self.assertIsNone(get_active_adaptive_proposal(athlete_id="aaron", week_start="2026-11-30"))
        self.assertEqual(list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30", active_only=True), [])
        # Re-saving same invalidated proposal does not reactivate it
        res_resave = save_adaptive_proposal(copy.deepcopy(proposal))
        self.assertTrue(res_resave["deduplicated"])
        self.assertEqual(res_resave["status"], "invalid")

        events = get_proposal_events(proposal["proposal_uuid"], athlete_id="aaron")
        event_types = [e["event_type"] for e in events]
        self.assertIn("marked_invalid", event_types)

    def test_15b_different_context_and_plan_change_invalidation(self):
        p1 = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_alpha"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        p2 = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_beta"),
            athlete_id="aaron",
            created_at="2026-12-03T10:05:00Z",
        )
        self.assertNotEqual(p1["idempotency_key"], p2["idempotency_key"])
        r1 = save_adaptive_proposal(p1)
        r2 = save_adaptive_proposal(p2)
        self.assertFalse(r1["deduplicated"])
        self.assertFalse(r2["deduplicated"])

        # Plan change invalidates all active proposals for that week
        inv_count = invalidate_stale_proposals(
            athlete_id="aaron",
            week_start="2026-11-30",
            current_original_plan_hash="different_plan_hash_xyz",
            current_source_data_hash=None,
            new_status="invalid",
            reason="plan_modified",
        )
        self.assertEqual(inv_count, 2)
        self.assertIsNone(get_active_adaptive_proposal(athlete_id="aaron", week_start="2026-11-30"))

    def test_16_transactional_rollback_leaves_zero_rows_on_event_failure(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_tx"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        real_get_conn = database._get_conn

        class _FailingEventCursor:
            def __init__(self, inner):
                self._inner = inner

            @property
            def description(self):
                return self._inner.description

            def execute(self, sql, params=None):
                if "INSERT INTO adaptive_proposal_events" in sql:
                    raise RuntimeError("Simulated event insert failure")
                return self._inner.execute(sql, params or ())

            def fetchone(self):
                return self._inner.fetchone()

            def fetchall(self):
                return self._inner.fetchall()

            def close(self):
                return self._inner.close()

        class _FailingConnWrapper:
            _is_sqlite = True

            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return _FailingEventCursor(self._inner.cursor())

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                return self._inner.close()

        with patch("database._get_conn", side_effect=lambda: _FailingConnWrapper(real_get_conn())):
            with self.assertRaises(RuntimeError):
                save_adaptive_proposal(proposal)

        # Verify rollback left 0 rows in both tables
        conn = real_get_conn()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM adaptive_proposals")
        proposals_count = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM adaptive_proposal_events")
        events_count = cur.fetchone()[0]
        conn.close()

        self.assertEqual(proposals_count, 0)
        self.assertEqual(events_count, 0)

    def test_17_concurrent_save_adaptive_proposal_produces_single_row(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_conc"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        results = []
        errors = []
        lock = threading.Lock()

        def _worker():
            try:
                res = save_adaptive_proposal(copy.deepcopy(proposal))
                with lock:
                    results.append(res)
            except Exception as exc:  # pragma: no cover - shouldn't happen
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 5)
        listed = list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30")
        self.assertEqual(len(listed), 1)
        non_dedup = [r for r in results if not r["deduplicated"]]
        self.assertEqual(len(non_dedup), 1)


class TestAdaptiveHistoryPostgresCompat(unittest.TestCase):
    def test_18_mocked_postgres_uses_percent_s_and_serial_ddl(self):
        executed_sql = []

        class _FakePgCursor:
            description = []
            rowcount = 1

            def __init__(self):
                self._last_sql = ""

            def execute(self, sql, params=None):
                self._last_sql = sql
                executed_sql.append((sql, params))

            def fetchone(self):
                if "SELECT proposal_uuid, status FROM adaptive_proposals" in self._last_sql:
                    return None
                return None

            def fetchall(self):
                return []

            def close(self):
                pass

        class _FakePgConn:
            __module__ = "psycopg2.extensions"
            _is_sqlite = False

            def cursor(self):
                return _FakePgCursor()

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        # 1. Verify DDL helper uses SERIAL PRIMARY KEY for Postgres
        pg_cur = _FakePgCursor()
        database._ensure_adaptive_tables(pg_cur, "SERIAL PRIMARY KEY")
        ddl_joined = "\n".join(sql for sql, _ in executed_sql)
        self.assertIn("SERIAL PRIMARY KEY", ddl_joined)
        self.assertIn("adaptive_proposals", ddl_joined)
        self.assertIn("adaptive_proposal_events", ddl_joined)

        # 2. Verify save_adaptive_proposal uses %s placeholders for Postgres
        executed_sql.clear()
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_pg"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        with patch.object(database, "_DB_INITIALIZED", True), patch("database._get_conn", return_value=_FakePgConn()):
            res = save_adaptive_proposal(proposal)

        self.assertFalse(res["deduplicated"])
        insert_sqls = [sql for sql, _ in executed_sql if "INSERT INTO" in sql]
        self.assertEqual(len(insert_sqls), 2)
        for sql in insert_sqls:
            self.assertIn("%s", sql)
            self.assertNotIn("?", sql)


class TestAdaptiveLifecycleAndApply(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_lifecycle.db"
        database.DATABASE_URL = ""
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def _create_saved_proposal(self, *, plan=None, decision=None, ctx=None):
        p = plan or _sample_plan()
        d = decision or _sample_decision()
        c = ctx or _sample_context("ctx_lc")
        database.set_setting("locked_weekly_plan", json.dumps(p, ensure_ascii=False))
        prop = build_adaptive_proposal(p, d, c, athlete_id="aaron", created_at="2026-12-03T10:00:00Z")
        save_adaptive_proposal(prop)
        return prop, p

    def test_19_accept_and_apply_complete_lifecycle(self):
        prop, orig_plan = self._create_saved_proposal()
        accepted = accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )
        self.assertEqual(accepted["status"], "accepted")

        applied_res = apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])
        self.assertTrue(applied_res["applied"])
        self.assertEqual(applied_res["proposal"]["status"], "applied")
        self.assertGreater(applied_res["changes_applied"], 0)

        stored_plan = json.loads(database.get_setting("locked_weekly_plan"))
        # Lunes (Descanso, completado) unchanged; Martes (pending) updated
        self.assertEqual(stored_plan["dias"][0], orig_plan["dias"][0])
        self.assertNotEqual(stored_plan["dias"][1]["duracion_min"], orig_plan["dias"][1]["duracion_min"])

        events = [e["event_type"] for e in get_proposal_events(prop["proposal_uuid"], "aaron")]
        self.assertEqual(events, ["created", "accepted", "applied"])

        # Re-applying already applied proposal must fail
        with self.assertRaises(AdaptiveProposalConflictError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])

    def test_20_reject_with_reason_and_reject_without_reason(self):
        prop, _ = self._create_saved_proposal()
        with self.assertRaises(AdaptiveProposalValidationError):
            reject_adaptive_proposal(prop["proposal_uuid"], "aaron", reason="   \n\t  ")

        rejected = reject_adaptive_proposal(prop["proposal_uuid"], "aaron", reason="  Prefiero mantener semana suave  ")
        self.assertEqual(rejected["status"], "rejected")
        events = get_proposal_events(prop["proposal_uuid"], "aaron")
        self.assertEqual(events[-1]["event_type"], "rejected")
        self.assertEqual(events[-1]["reason"], "Prefiero mantener semana suave")

    def test_21_accept_blocks_obsolete_invalidated_and_abstention(self):
        prop, _ = self._create_saved_proposal()
        # Obsolete hash
        with self.assertRaises(AdaptiveProposalValidationError):
            accept_adaptive_proposal(
                prop["proposal_uuid"],
                "aaron",
                current_original_plan_hash="different_plan_hash",
                current_source_data_hash=prop["source_data_hash"],
            )

        # Invalidated proposal
        invalidate_stale_proposals(
            athlete_id="aaron",
            week_start="2026-11-30",
            current_original_plan_hash="different_plan_hash",
            current_source_data_hash=prop["source_data_hash"],
        )
        with self.assertRaises(AdaptiveProposalConflictError):
            accept_adaptive_proposal(
                prop["proposal_uuid"],
                "aaron",
                current_original_plan_hash=prop["original_plan_hash"],
                current_source_data_hash=prop["source_data_hash"],
            )

        # Abstention proposal
        abs_dec = AdaptiveDecision(
            rules_version=RULES_VERSION,
            reference_date="2026-12-03",
            triggered_rule_id="R0_DATA_GATE",
            allowed_action="ABSTAIN_INSUFFICIENT_DATA",
            bounds=ActionBounds(0.0, 0.0, False, True, 0),
            abstained=True,
            abstention_reason="Datos insuficientes.",
            confidence="baja",
        )
        abs_prop, _ = self._create_saved_proposal(decision=abs_dec, ctx=_sample_context("ctx_abs"))
        with self.assertRaises(AdaptiveProposalValidationError):
            accept_adaptive_proposal(
                abs_prop["proposal_uuid"],
                "aaron",
                current_original_plan_hash=abs_prop["original_plan_hash"],
                current_source_data_hash=abs_prop["source_data_hash"],
            )

    def test_22_double_accept_and_concurrent_accept_vs_reject(self):
        prop, _ = self._create_saved_proposal()
        accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )
        with self.assertRaises(AdaptiveProposalConflictError):
            accept_adaptive_proposal(
                prop["proposal_uuid"],
                "aaron",
                current_original_plan_hash=prop["original_plan_hash"],
                current_source_data_hash=prop["source_data_hash"],
            )

        # Concurrent accept vs reject on fresh proposal
        prop2, _ = self._create_saved_proposal(ctx=_sample_context("ctx_race"))
        outcomes = []
        conflicts = []
        lock = threading.Lock()

        def _do_accept():
            try:
                accept_adaptive_proposal(
                    prop2["proposal_uuid"],
                    "aaron",
                    current_original_plan_hash=prop2["original_plan_hash"],
                    current_source_data_hash=prop2["source_data_hash"],
                )
                with lock:
                    outcomes.append("accepted")
            except AdaptiveProposalConflictError:
                with lock:
                    conflicts.append("accept_conflict")

        def _do_reject():
            try:
                reject_adaptive_proposal(prop2["proposal_uuid"], "aaron", reason="No quiero cambios")
                with lock:
                    outcomes.append("rejected")
            except AdaptiveProposalConflictError:
                with lock:
                    conflicts.append("reject_conflict")

        t1 = threading.Thread(target=_do_accept)
        t2 = threading.Thread(target=_do_reject)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(outcomes), 1)
        self.assertEqual(len(conflicts), 1)
        final_prop = get_adaptive_proposal(prop2["proposal_uuid"], "aaron")
        self.assertEqual(final_prop["status"], outcomes[0])

    def test_23_apply_requires_accepted_and_detects_calendar_drift_and_protected_days(self):
        prop, orig_plan = self._create_saved_proposal()
        # Apply without accept
        with self.assertRaises(AdaptiveProposalConflictError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])

        accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )

        # Missing current_source_data_hash -> blocked
        with self.assertRaises(AdaptiveProposalValidationError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron")

        # Changed source_data_hash -> blocked
        with self.assertRaises(AdaptiveProposalValidationError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash="changed_src_hash")

        # Calendar mutated between accept and apply -> hash mismatch
        drifted_plan = copy.deepcopy(orig_plan)
        drifted_plan["dias"][1]["duracion_min"] = 99
        database.set_setting("locked_weekly_plan", json.dumps(drifted_plan, ensure_ascii=False))
        with self.assertRaises(AdaptiveProposalValidationError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])
        # Status remains accepted, drifted_plan untouched
        self.assertEqual(get_adaptive_proposal(prop["proposal_uuid"], "aaron")["status"], "accepted")

        # Restore original plan, but tamper a diff to target completed Lunes or invalid diff
        database.set_setting("locked_weekly_plan", json.dumps(orig_plan, ensure_ascii=False))
        conn = database._get_conn()
        cur = conn.cursor()
        bad_diffs = [{"fecha": "2026-11-30", "after": {"duracion_min": 30}}]  # Lunes is Descanso + completado
        cur.execute("UPDATE adaptive_proposals SET diffs_json = ? WHERE proposal_uuid = ?", (json.dumps(bad_diffs), prop["proposal_uuid"]))
        conn.commit()
        conn.close()
        with self.assertRaises(AdaptiveProposalValidationError):
            apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), orig_plan)
        self.assertEqual(get_adaptive_proposal(prop["proposal_uuid"], "aaron")["status"], "accepted")

    def test_24_apply_rollback_on_event_insert_failure_leaves_calendar_and_status_intact(self):
        prop, orig_plan = self._create_saved_proposal()
        accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )
        real_get_conn = database._get_conn

        class _FailingApplyEventCursor:
            def __init__(self, inner):
                self._inner = inner

            @property
            def description(self):
                return self._inner.description

            @property
            def rowcount(self):
                return self._inner.rowcount

            def execute(self, sql, params=None):
                if "INSERT INTO adaptive_proposal_events" in sql:
                    raise RuntimeError("Simulated applied event insert failure")
                return self._inner.execute(sql, params or ())

            def fetchone(self):
                return self._inner.fetchone()

            def fetchall(self):
                return self._inner.fetchall()

            def close(self):
                return self._inner.close()

        class _FailingApplyConn:
            _is_sqlite = True

            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return _FailingApplyEventCursor(self._inner.cursor())

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                return self._inner.close()

        with patch("database._get_conn", side_effect=lambda: _FailingApplyConn(real_get_conn())):
            with self.assertRaises(RuntimeError):
                apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])

        # Calendar AND proposal status AND events must be completely rolled back!
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), orig_plan)
        self.assertEqual(get_adaptive_proposal(prop["proposal_uuid"], "aaron")["status"], "accepted")
        events = [e["event_type"] for e in get_proposal_events(prop["proposal_uuid"], "aaron")]
        self.assertEqual(events, ["created", "accepted"])

    def test_25_concurrent_apply_and_concurrent_invalidate_vs_accept(self):
        # 1. Two simultaneous apply_adaptive_proposal calls -> exactly 1 succeeds, 1 conflict
        prop, _ = self._create_saved_proposal()
        accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )
        applied_ok = []
        apply_conflicts = []
        lock = threading.Lock()

        def _do_apply():
            try:
                apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])
                with lock:
                    applied_ok.append(True)
            except AdaptiveProposalConflictError:
                with lock:
                    apply_conflicts.append(True)

        t1 = threading.Thread(target=_do_apply)
        t2 = threading.Thread(target=_do_apply)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(applied_ok), 1)
        self.assertEqual(len(apply_conflicts), 1)
        events = [e["event_type"] for e in get_proposal_events(prop["proposal_uuid"], "aaron")]
        self.assertEqual(events.count("applied"), 1)

        # 2. Concurrent invalidate_stale_proposals vs accept_adaptive_proposal -> consistent single winner
        prop2, _ = self._create_saved_proposal(ctx=_sample_context("ctx_inv_race"))
        race_results = []

        def _do_inv():
            cnt = invalidate_stale_proposals(
                athlete_id="aaron",
                week_start="2026-11-30",
                current_original_plan_hash=prop2["original_plan_hash"],
                current_source_data_hash="changed_ctx_hash",
            )
            with lock:
                race_results.append(("inv", cnt))

        def _do_acc():
            try:
                accept_adaptive_proposal(
                    prop2["proposal_uuid"],
                    "aaron",
                    current_original_plan_hash=prop2["original_plan_hash"],
                    current_source_data_hash=prop2["source_data_hash"],
                )
                with lock:
                    race_results.append(("acc", True))
            except AdaptiveProposalConflictError:
                with lock:
                    race_results.append(("acc", False))

        ti = threading.Thread(target=_do_inv)
        ta = threading.Thread(target=_do_acc)
        ti.start()
        ta.start()
        ti.join()
        ta.join()

        final_st = get_adaptive_proposal(prop2["proposal_uuid"], "aaron")["status"]
        self.assertIn(final_st, ("invalid", "accepted"))

    def test_26_invalidate_accepted_proposal_blocks_apply_and_preserves_terminal_states(self):
        prop_acc, orig_plan = self._create_saved_proposal(ctx=_sample_context("ctx_inv_acc"))
        accept_adaptive_proposal(
            prop_acc["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop_acc["original_plan_hash"],
            current_source_data_hash=prop_acc["source_data_hash"],
        )

        # Also create a rejected proposal (terminal)
        prop_rej, _ = self._create_saved_proposal(ctx=_sample_context("ctx_rej_term"))
        reject_adaptive_proposal(prop_rej["proposal_uuid"], "aaron", reason="Rechazo manual")

        # Invalidate with changed source_data_hash -> accepted becomes invalid, rejected stays rejected
        inv_cnt = invalidate_stale_proposals(
            athlete_id="aaron",
            week_start="2026-11-30",
            current_original_plan_hash=prop_acc["original_plan_hash"],
            current_source_data_hash="new_source_hash_after_accept",
        )
        self.assertEqual(inv_cnt, 1)
        self.assertEqual(get_adaptive_proposal(prop_acc["proposal_uuid"], "aaron")["status"], "invalid")
        self.assertEqual(get_adaptive_proposal(prop_rej["proposal_uuid"], "aaron")["status"], "rejected")

        # Applying invalidated proposal is blocked and calendar remains intact
        with self.assertRaises(AdaptiveProposalConflictError):
            apply_adaptive_proposal(prop_acc["proposal_uuid"], "aaron", current_source_data_hash=prop_acc["source_data_hash"])
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), orig_plan)

    def test_27_concurrent_invalidate_vs_apply_and_invalidation_event_rollback(self):
        # 1. Concurrent invalidate vs apply on accepted proposal
        prop, orig_plan = self._create_saved_proposal(ctx=_sample_context("ctx_inv_apply"))
        accept_adaptive_proposal(
            prop["proposal_uuid"],
            "aaron",
            current_original_plan_hash=prop["original_plan_hash"],
            current_source_data_hash=prop["source_data_hash"],
        )
        outcomes = []
        lock = threading.Lock()

        def _do_inv():
            cnt = invalidate_stale_proposals(
                athlete_id="aaron",
                week_start="2026-11-30",
                current_original_plan_hash=prop["original_plan_hash"],
                current_source_data_hash="stale_ctx_xyz",
            )
            with lock:
                outcomes.append(("inv", cnt))

        def _do_app():
            try:
                apply_adaptive_proposal(prop["proposal_uuid"], "aaron", current_source_data_hash=prop["source_data_hash"])
                with lock:
                    outcomes.append(("app", True))
            except AdaptiveProposalConflictError:
                with lock:
                    outcomes.append(("app", False))

        t1 = threading.Thread(target=_do_inv)
        t2 = threading.Thread(target=_do_app)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        final_status = get_adaptive_proposal(prop["proposal_uuid"], "aaron")["status"]
        self.assertIn(final_status, ("invalid", "applied"))
        # Never both applied and invalidated
        if final_status == "invalid":
            self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), orig_plan)

        # 2. Rollback if invalidation event insert fails
        prop_rb, _ = self._create_saved_proposal(ctx=_sample_context("ctx_inv_rb"))
        real_get_conn = database._get_conn

        class _FailInvEventCursor:
            def __init__(self, inner):
                self._inner = inner

            @property
            def description(self):
                return self._inner.description

            @property
            def rowcount(self):
                return self._inner.rowcount

            def execute(self, sql, params=None):
                if "INSERT INTO adaptive_proposal_events" in sql:
                    raise RuntimeError("Simulated invalidation event failure")
                return self._inner.execute(sql, params or ())

            def fetchone(self):
                return self._inner.fetchone()

            def fetchall(self):
                return self._inner.fetchall()

            def close(self):
                return self._inner.close()

        class _FailInvConn:
            _is_sqlite = True

            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return _FailInvEventCursor(self._inner.cursor())

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                return self._inner.close()

        with patch("database._get_conn", side_effect=lambda: _FailInvConn(real_get_conn())):
            with self.assertRaises(RuntimeError):
                invalidate_stale_proposals(
                    athlete_id="aaron",
                    week_start="2026-11-30",
                    current_original_plan_hash="different_hash",
                    current_source_data_hash=prop_rb["source_data_hash"],
                )
        self.assertEqual(get_adaptive_proposal(prop_rb["proposal_uuid"], "aaron")["status"], "proposed")

    def test_28_postgres_on_conflict_idempotency_and_non_idempotency_integrity_error(self):
        proposal = build_adaptive_proposal(
            _sample_plan(),
            _sample_decision(),
            _sample_context("ctx_pg_race"),
            athlete_id="aaron",
            created_at="2026-12-03T10:00:00Z",
        )
        cols = [
            "proposal_uuid", "idempotency_key", "athlete_id", "week_start", "status", "applicable",
            "triggered_rule_id", "rules_version", "source_data_hash", "original_plan_hash",
            "original_plan_json", "proposed_plan_json", "diffs_json", "decision_json",
            "evidences_json", "limitations_json", "confidence_level", "volume_delta_pct",
            "created_at", "updated_at",
        ]
        existing_row = (
            proposal["proposal_uuid"], proposal["idempotency_key"], "aaron", proposal["week_start"],
            "proposed", 1, proposal["triggered_rule_id"], proposal["rules_version"],
            proposal["source_data_hash"], proposal["original_plan_hash"],
            json.dumps(proposal["original_plan"]), json.dumps(proposal["proposed_plan"]),
            json.dumps(proposal["diffs"]), json.dumps(proposal["decision"]),
            json.dumps(proposal["evidences"]), json.dumps(proposal["limitations"]),
            proposal["confidence_level"], proposal["volume_delta_pct"],
            proposal["created_at"], proposal["created_at"],
        )

        # 1. Concurrent collision: INSERT ... ON CONFLICT (idempotency_key) DO NOTHING -> rowcount=0 -> re-select returns deduplicated=True
        class _CollisionPgCursor:
            def __init__(self):
                self._select_calls = 0
                self.rowcount = 1
                self.description = [(c,) for c in cols]
                self.sqls = []

            def execute(self, sql, params=None):
                self.sqls.append(sql)
                if "SELECT * FROM adaptive_proposals WHERE idempotency_key" in sql:
                    self._select_calls += 1
                elif "INSERT INTO adaptive_proposals" in sql:
                    self.rowcount = 0

            def fetchall(self):
                if self._select_calls == 1:
                    return []  # initial SELECT before INSERT saw nothing
                return [existing_row]  # post-conflict SELECT finds winner's row

            def close(self):
                pass

        class _CollisionPgConn:
            __module__ = "psycopg2.extensions"
            _is_sqlite = False

            def __init__(self):
                self.cur = _CollisionPgCursor()
                self.committed = False
                self.rolled_back = False

            def cursor(self):
                return self.cur

            def commit(self):
                self.committed = True

            def rollback(self):
                self.rolled_back = True

            def close(self):
                pass

        pg_conn = _CollisionPgConn()
        with patch.object(database, "_DB_INITIALIZED", True), patch("database._get_conn", return_value=pg_conn):
            res = save_adaptive_proposal(copy.deepcopy(proposal))
        self.assertTrue(res["deduplicated"])
        self.assertTrue(pg_conn.committed)
        self.assertTrue(any("ON CONFLICT (idempotency_key) DO NOTHING" in s for s in pg_conn.cur.sqls))

        # 2. Non-idempotency IntegrityError (e.g. NOT NULL violation) must NOT be hidden
        class _ErrorPgCursor(_CollisionPgCursor):
            def execute(self, sql, params=None):
                if "INSERT INTO adaptive_proposals" in sql:
                    raise RuntimeError("IntegrityError: null value in column week_start violates not-null constraint")
                super().execute(sql, params)

        pg_err_conn = _CollisionPgConn()
        pg_err_conn.cur = _ErrorPgCursor()
        with patch.object(database, "_DB_INITIALIZED", True), patch("database._get_conn", return_value=pg_err_conn):
            with self.assertRaises(RuntimeError):
                save_adaptive_proposal(copy.deepcopy(proposal))
        self.assertTrue(pg_err_conn.rolled_back)


if __name__ == "__main__":
    unittest.main()
