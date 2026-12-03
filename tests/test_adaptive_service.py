"""
Unit tests for adaptive_service.py (Subphase 6.4: Adaptive Coach Orchestration).
Uses temporary SQLite DB and mocked Gemini; zero real API calls and zero Garmin writes.
"""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import adaptive_coach
import adaptive_history
import adaptive_service
import database
import garmin_client
from tests.test_adaptive_coach import _mock_genai_with_payload, _valid_gemini_payload
from tests.test_adaptive_plan import _sample_weekly_plan
from tests.test_adaptive_rules import _base_ctx


class TestAdaptiveService(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_api_key = os.environ.get("GEMINI_API_KEY")

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_adaptive_service.db"
        database.DATABASE_URL = ""
        database._DB_INITIALIZED = False
        database.init_db()
        adaptive_coach.invalidate_explanation_cache()
        os.environ["GEMINI_API_KEY"] = "fake-test-key"

    def tearDown(self):
        adaptive_coach.invalidate_explanation_cache()
        if self._orig_api_key is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = self._orig_api_key
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def _run_with_mock_gemini(self, *, ctx=None, plan=None, build_weeks=0, report=None, use_gemini=True, use_cache=True):
        c = ctx or _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=0.5)
        p = plan or _sample_weekly_plan()
        # Run first without Gemini to get exact deterministic proposal IDs for valid mock payload
        with patch.object(adaptive_coach, "HAS_GENAI", False):
            preview = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=c,
                weekly_plan=p,
                athlete_report=report,
                consecutive_build_weeks=build_weeks,
                use_gemini=False,
                use_cache=False,
            )
        if not use_gemini:
            return preview, None
        adaptive_coach.invalidate_explanation_cache()
        fake_genai, fake_client = _mock_genai_with_payload(_valid_gemini_payload(preview["proposal"]))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=c,
                weekly_plan=p,
                athlete_report=report,
                consecutive_build_weeks=build_weeks,
                use_gemini=True,
                use_cache=use_cache,
            )
        return res, fake_client

    def test_01_full_flow_hold_plan(self):
        res, _ = self._run_with_mock_gemini(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=0.5))
        self.assertEqual(res["allowed_action"], "HOLD_PLAN")
        self.assertEqual(res["service_status"], "ok")
        self.assertEqual(res["source_mode"], "gemini_live")
        self.assertFalse(res["applicable"])

    def test_02_full_flow_increase_volume_moderate(self):
        res, _ = self._run_with_mock_gemini(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        self.assertEqual(res["allowed_action"], "INCREASE_VOLUME_MODERATE")
        self.assertTrue(res["applicable"])
        self.assertGreater(res["volume_delta_pct"], 0.0)
        self.assertLessEqual(res["volume_delta_pct"], 10.0)
        self.assertEqual(res["source_mode"], "gemini_live")

    def test_03_full_flow_reduce_volume(self):
        res, _ = self._run_with_mock_gemini(
            ctx=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
            build_weeks=3,
        )
        self.assertEqual(res["allowed_action"], "REDUCE_VOLUME")
        self.assertTrue(res["applicable"])
        self.assertLess(res["volume_delta_pct"], 0.0)

    def test_04_flow_preventive_deload(self):
        res, _ = self._run_with_mock_gemini(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            build_weeks=4,
            use_gemini=False,
        )
        self.assertEqual(res["triggered_rule_id"], "R4_DELOAD_CYCLE")
        self.assertEqual(res["confidence_level"], "media")
        self.assertIn("preventiva", res["explanation"]["summary"].lower())

    def test_05_flow_demonstrated_fatigue(self):
        res, _ = self._run_with_mock_gemini(
            ctx=_base_ctx(ctl=40.0, atl=58.0, tsb=-18.0, sleep_h=5.0, readiness_estado="precaucion"),
            use_gemini=False,
        )
        self.assertEqual(res["triggered_rule_id"], "R2_ACUTE_OVERLOAD")
        self.assertIn(res["allowed_action"], ("SWAP_HARD_TO_EASY", "RECOMMEND_REST"))

    def test_06_flow_abstention_on_pain(self):
        res, _ = self._run_with_mock_gemini(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0),
            report={"pain": True, "physical_discomfort": "molestia gemelo"},
            use_gemini=False,
        )
        self.assertEqual(res["triggered_rule_id"], "R1_PAIN_OR_ILLNESS")
        self.assertEqual(res["service_status"], "abstained")
        self.assertFalse(res["applicable"])

    def test_07_insufficient_data_abstains(self):
        ctx_insuf = _base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=0)
        res, _ = self._run_with_mock_gemini(ctx=ctx_insuf, use_gemini=False)
        self.assertEqual(res["triggered_rule_id"], "R0_DATA_GATE")
        self.assertEqual(res["service_status"], "abstained")
        self.assertEqual(res["confidence_level"], "baja")
        self.assertFalse(res["applicable"])

    def test_08_proposal_persisted_and_verified_in_db(self):
        res, _ = self._run_with_mock_gemini(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0), use_gemini=False)
        self.assertTrue(res["persistence"]["saved"])
        self.assertTrue(res["persistence"]["verified_in_db"])
        fetched = adaptive_history.get_adaptive_proposal(res["proposal_uuid"], athlete_id="aaron")
        self.assertIsNotNone(fetched)
        events = adaptive_history.get_proposal_events(res["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "created")

    def test_09_persistence_error_raises_stage_error(self):
        with patch("adaptive_history.save_adaptive_proposal", side_effect=RuntimeError("DB disk full")):
            with self.assertRaises(adaptive_service.AdaptiveServiceStageError) as ctx_err:
                adaptive_service.run_adaptive_coach_cycle(
                    athlete_id="aaron",
                    context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0),
                    weekly_plan=_sample_weekly_plan(),
                    use_gemini=False,
                )
        self.assertEqual(ctx_err.exception.stage, "persistence")

    def test_10_gemini_error_uses_fallback_without_invalidating_proposal(self):
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("Gemini outage")
        fake_genai = MagicMock()
        fake_genai.Client.return_value = fake_client

        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
                weekly_plan=_sample_weekly_plan(),
                use_gemini=True,
                use_cache=False,
            )

        self.assertEqual(res["service_status"], "fallback_explanation")
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertEqual(res["status"], "proposed")
        fetched = adaptive_history.get_adaptive_proposal(res["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(fetched["status"], "proposed")

    def test_11_and_19_idempotency_no_duplicate_proposals_or_gemini_calls(self):
        c = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)
        p = _sample_weekly_plan()
        from adaptive_plan import build_adaptive_proposal
        from adaptive_rules import evaluate_adaptive_rules
        expected_prop = build_adaptive_proposal(p, evaluate_adaptive_rules(c), c, athlete_id="aaron")
        fake_genai, fake_client = _mock_genai_with_payload(_valid_gemini_payload(expected_prop))

        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res1 = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=c,
                weekly_plan=p,
                use_gemini=True,
                use_cache=True,
            )
            res2 = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=c,
                weekly_plan=p,
                use_gemini=True,
                use_cache=True,
            )

        self.assertEqual(res1["proposal_uuid"], res2["proposal_uuid"])
        self.assertFalse(res1["persistence"]["deduplicated"])
        self.assertTrue(res2["persistence"]["deduplicated"])
        self.assertTrue(res2["explanation"]["cache_hit"])
        self.assertEqual(fake_client.models.generate_content.call_count, 1)
        self.assertEqual(len(adaptive_history.list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30")), 1)

    def test_12_and_13_context_change_new_hash_and_invalidates_obsolete_proposal(self):
        p = _sample_weekly_plan()
        r1, _ = self._run_with_mock_gemini(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0), plan=p, use_gemini=False)
        r2, _ = self._run_with_mock_gemini(ctx=_base_ctx(ctl=45.0, atl=52.0, tsb=-7.0, ef_pct=0.5), plan=p, use_gemini=False)

        self.assertNotEqual(r1["source_data_hash"], r2["source_data_hash"])
        self.assertNotEqual(r1["proposal_uuid"], r2["proposal_uuid"])
        old_row = adaptive_history.get_adaptive_proposal(r1["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(old_row["status"], "invalid")
        active = adaptive_history.get_active_adaptive_proposal(athlete_id="aaron", week_start="2026-11-30")
        self.assertEqual(active["proposal_uuid"], r2["proposal_uuid"])

    def test_14_and_15_and_16_ids_hashes_and_confidence_consistent(self):
        res, _ = self._run_with_mock_gemini(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            build_weeks=4,
            use_gemini=True,
            use_cache=False,
        )
        self.assertEqual(res["proposal_id"], res["proposal_uuid"])
        self.assertEqual(res["proposal_id"], res["proposal"]["proposal_uuid"])
        self.assertEqual(res["proposal_id"], res["explanation"]["proposal_id"])
        self.assertEqual(res["source_data_hash"], res["proposal"]["source_data_hash"])
        self.assertEqual(res["source_data_hash"], res["explanation"]["source_data_hash"])
        self.assertEqual(res["confidence_level"], res["decision"]["confidence"])
        self.assertEqual(res["confidence_level"], res["explanation"]["confidence"])

    def test_17_gemini_cannot_alter_decision_or_percentages(self):
        c = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)
        p = _sample_weekly_plan()
        with patch.object(adaptive_coach, "HAS_GENAI", False):
            preview = adaptive_service.run_adaptive_coach_cycle(context_v1=c, weekly_plan=p, use_gemini=False, use_cache=False)

        bad_payload = _valid_gemini_payload(preview["proposal"], summary="Subimos volumen un +40%.", confidence="baja")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_service.run_adaptive_coach_cycle(context_v1=c, weekly_plan=p, use_gemini=True, use_cache=False)

        self.assertEqual(res["service_status"], "fallback_explanation")
        self.assertEqual(res["volume_delta_pct"], preview["volume_delta_pct"])
        self.assertEqual(res["confidence_level"], preview["confidence_level"])
        self.assertEqual(res["allowed_action"], preview["allowed_action"])

    def test_18_original_calendar_and_locked_weekly_plan_intact(self):
        plan = _sample_weekly_plan()
        plan_copy = copy.deepcopy(plan)
        database.set_setting("locked_weekly_plan", json.dumps(plan, ensure_ascii=False))

        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
            weekly_plan=None,  # read directly from locked_weekly_plan
            use_gemini=False,
        )
        stored_locked = json.loads(database.get_setting("locked_weekly_plan"))
        self.assertEqual(stored_locked, plan_copy)
        self.assertTrue(res["applicable"])

    def test_20_zero_garmin_writes_performed(self):
        with patch.object(garmin_client, "get_garmin_client", side_effect=AssertionError("Garmin access forbidden")):
            res = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
                weekly_plan=_sample_weekly_plan(),
                use_gemini=False,
            )
        self.assertEqual(res["service_status"], "ok")

    def test_21_abstention_persisted_for_audit_but_never_active_recommendation(self):
        ctx_insuf = _base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=0)
        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=ctx_insuf,
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
        )
        self.assertEqual(res["allowed_action"], "ABSTAIN_INSUFFICIENT_DATA")
        self.assertFalse(res["applicable"])
        self.assertTrue(res["persistence"]["saved"])
        self.assertTrue(res["persistence"]["audit_only"])
        self.assertFalse(res["persistence"]["is_active_recommendation"])
        self.assertIn("abstiene", res["explanation"]["summary"].lower())
        # Must NOT appear as an active recommendation
        self.assertIsNone(adaptive_service.get_active_recommendation(athlete_id="aaron", week_start="2026-11-30"))

    def test_22_save_failure_preserves_prior_valid_proposal(self):
        # 1. Persist valid initial proposal
        r1 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
        )
        self.assertEqual(r1["status"], "proposed")

        # 2. Second run with changed context fails during save_adaptive_proposal
        with patch("adaptive_history.save_adaptive_proposal", side_effect=RuntimeError("Simulated save failure")):
            with self.assertRaises(adaptive_service.AdaptiveServiceStageError) as err:
                adaptive_service.run_adaptive_coach_cycle(
                    athlete_id="aaron",
                    context_v1=_base_ctx(ctl=45.0, atl=52.0, tsb=-7.0, ef_pct=0.5),
                    weekly_plan=_sample_weekly_plan(),
                    use_gemini=False,
                )
        self.assertEqual(err.exception.stage, "persistence")

        # 3. Prior valid proposal MUST still be 'proposed' and active!
        prior = adaptive_history.get_adaptive_proposal(r1["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(prior["status"], "proposed")
        active = adaptive_service.get_active_recommendation(athlete_id="aaron", week_start="2026-11-30")
        self.assertEqual(active["proposal_uuid"], r1["proposal_uuid"])

    def test_23_explanation_never_associated_with_other_proposal_id(self):
        r1 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
            use_cache=True,
        )
        r2 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
            weekly_plan=_sample_weekly_plan(),
            consecutive_build_weeks=3,
            use_gemini=False,
            use_cache=True,
        )
        self.assertNotEqual(r1["proposal_uuid"], r2["proposal_uuid"])
        self.assertEqual(r1["explanation"]["proposal_id"], r1["proposal_uuid"])
        self.assertEqual(r2["explanation"]["proposal_id"], r2["proposal_uuid"])
        self.assertNotEqual(r1["explanation"]["proposal_id"], r2["explanation"]["proposal_id"])

    def test_24_invalidated_proposal_never_returns_as_active_recommendation(self):
        r1 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
        )
        r2 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=52.0, tsb=-7.0, ef_pct=0.5),
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
        )
        old = adaptive_history.get_adaptive_proposal(r1["proposal_uuid"], athlete_id="aaron")
        self.assertEqual(old["status"], "invalid")
        # r2 is HOLD_PLAN (applicable=False), so active recommendation is None and r1 is never returned
        self.assertIsNone(adaptive_service.get_active_recommendation(athlete_id="aaron", week_start="2026-11-30"))

    def test_25_save_succeeds_and_invalidation_fails_returns_single_latest_active_recommendation(self):
        # 1. Persist valid initial applicable recommendation r1
        r1 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0),
            weekly_plan=_sample_weekly_plan(),
            use_gemini=False,
        )
        # 2. Second applicable recommendation r2 saves, then invalidation fails
        with patch("adaptive_history.invalidate_stale_proposals", side_effect=RuntimeError("Simulated invalidation failure")):
            with self.assertRaises(adaptive_service.AdaptiveServiceStageError) as err:
                adaptive_service.run_adaptive_coach_cycle(
                    athlete_id="aaron",
                    context_v1=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
                    weekly_plan=_sample_weekly_plan(),
                    consecutive_build_weeks=3,
                    use_gemini=False,
                )
        self.assertEqual(err.exception.stage, "persistence")

        # Both rows exist in DB with status='proposed', yet get_active_recommendation returns ONLY ONE (the latest)
        all_active = adaptive_history.list_adaptive_proposals(athlete_id="aaron", week_start="2026-11-30", active_only=True)
        self.assertEqual(len(all_active), 2)
        selected = adaptive_service.get_active_recommendation(athlete_id="aaron", week_start="2026-11-30")
        self.assertIsInstance(selected, dict)
        self.assertEqual(selected["proposal_uuid"], all_active[0]["proposal_uuid"])
        self.assertNotEqual(selected["proposal_uuid"], r1["proposal_uuid"])

    def test_26_service_accept_reject_and_apply_end_to_end(self):
        plan = _sample_weekly_plan()
        plan["dias"][3]["cancelado"] = True  # Jueves canceled -> must stay untouched
        plan["dias"].append({
            "dia": "Lunes Siguiente",
            "fecha": "2026-12-07",
            "es_hoy": False,
            "tipo": "Carrera Objetivo",
            "titulo": "10K Objetivo",
            "detalle": "Competición",
            "opcional": False,
            "duracion_min": 48,
            "distancia_km": 10.0,
            "zona_objetivo": "Z4",
            "completado": False,
            "cancelado": False,
        })
        database.set_setting("locked_weekly_plan", json.dumps(plan, ensure_ascii=False))
        ctx = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)

        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=ctx,
            weekly_plan=None,
            use_gemini=False,
        )
        p_uuid = res["proposal_uuid"]

        accepted = adaptive_service.accept_proposal(p_uuid, athlete_id="aaron", context_v1=ctx, weekly_plan=plan)
        self.assertEqual(accepted["status"], "accepted")

        applied = adaptive_service.apply_proposal(p_uuid, athlete_id="aaron", context_v1=ctx)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["proposal"]["status"], "applied")

        final_locked = json.loads(database.get_setting("locked_weekly_plan"))
        # Protected days untouched
        self.assertEqual(final_locked["dias"][0], plan["dias"][0])   # Descanso + completado
        self.assertEqual(final_locked["dias"][3], plan["dias"][3])   # cancelado
        self.assertEqual(final_locked["dias"][-1], plan["dias"][-1]) # Carrera Objetivo
        # Pending Tuesday cardio scaled
        self.assertGreater(final_locked["dias"][1]["duracion_min"], plan["dias"][1]["duracion_min"])

        # Reject flow on a second cycle
        ctx2 = _base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado")
        res2 = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=ctx2,
            weekly_plan=None,
            consecutive_build_weeks=3,
            use_gemini=False,
        )
        rejected = adaptive_service.reject_proposal(res2["proposal_uuid"], athlete_id="aaron", reason="Descanso suficiente")
        self.assertEqual(rejected["status"], "rejected")

    def test_27_apply_must_reject_when_source_data_hash_changed_after_accept(self):
        plan = _sample_weekly_plan()
        database.set_setting("locked_weekly_plan", json.dumps(plan, ensure_ascii=False))
        ctx1 = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)

        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=ctx1,
            weekly_plan=None,
            use_gemini=False,
        )
        p_uuid = res["proposal_uuid"]
        acc = adaptive_service.accept_proposal(p_uuid, athlete_id="aaron", context_v1=ctx1, weekly_plan=plan)
        self.assertEqual(acc["status"], "accepted")

        # Training data changes (source_data_hash changes), calendar stays identical
        ctx2 = _base_ctx(ctl=45.0, atl=55.0, tsb=-10.0, ef_pct=-3.0, readiness_estado="precaucion")
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_service.apply_proposal(
                p_uuid,
                athlete_id="aaron",
                context_v1=ctx2,
            )
        # Calendar must remain intact
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), plan)

    def test_28_apply_blocks_missing_or_invalid_context(self):
        plan = _sample_weekly_plan()
        database.set_setting("locked_weekly_plan", json.dumps(plan, ensure_ascii=False))
        ctx1 = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)

        res = adaptive_service.run_adaptive_coach_cycle(
            athlete_id="aaron",
            context_v1=ctx1,
            weekly_plan=None,
            use_gemini=False,
        )
        p_uuid = res["proposal_uuid"]
        adaptive_service.accept_proposal(p_uuid, athlete_id="aaron", context_v1=ctx1, weekly_plan=plan)

        # Invalid/empty context_v1 passed -> blocked with AdaptiveProposalValidationError
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_service.apply_proposal(p_uuid, athlete_id="aaron", context_v1={})

        # Missing DB context (no activities/summaries in DB) -> source_data_hash differs from ctx1 -> blocked
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_service.apply_proposal(p_uuid, athlete_id="aaron", context_v1=None)

        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), plan)
        self.assertEqual(adaptive_history.get_adaptive_proposal(p_uuid, athlete_id="aaron")["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
