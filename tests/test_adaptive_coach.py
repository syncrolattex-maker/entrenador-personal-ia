"""
Unit tests for adaptive_coach.py (Subphase 6.3: Gemini Adaptive Explanation).
Uses mocked Gemini client and temporary SQLite DB; zero real API calls or Garmin writes.
"""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import adaptive_coach
import database
from adaptive_plan import build_adaptive_proposal
from adaptive_rules import evaluate_adaptive_rules
from tests.test_adaptive_plan import _sample_weekly_plan
from tests.test_adaptive_rules import _base_ctx


def _build_real_proposal(
    *,
    ctx=None,
    consecutive_build_weeks=0,
    days_since_last_activity=None,
    athlete_report=None,
    plan=None,
    status="proposed",
):
    c = ctx or _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable")
    dec = evaluate_adaptive_rules(
        c,
        athlete_report=athlete_report,
        consecutive_build_weeks=consecutive_build_weeks,
        days_since_last_activity=days_since_last_activity,
    )
    prop = build_adaptive_proposal(
        plan or _sample_weekly_plan(),
        dec,
        c,
        athlete_id="aaron",
        created_at="2026-12-03T10:00:00Z",
    )
    prop["status"] = status
    return prop, c


def _valid_gemini_payload(proposal, **overrides):
    data = {
        "proposal_id": proposal["proposal_uuid"],
        "source_data_hash": proposal["source_data_hash"],
        "rules_version": proposal["rules_version"],
        "summary": f"Resumen verificado para {proposal['triggered_rule_id']}.",
        "decision_explanation": f"Se activó {proposal['triggered_rule_id']} respetando los límites.",
        "evidence_interpretation": " ".join(proposal.get("evidences") or ["Evidencia base verificada."]),
        "changes_explanation": [
            f"{d.get('dia')} ({d.get('fecha')}): {d.get('before', {}).get('titulo')} -> {d.get('after', {}).get('titulo')} "
            f"({d.get('before', {}).get('duracion_min')} min -> {d.get('after', {}).get('duracion_min')} min)."
            for d in (proposal.get("diffs") or [])
        ] or ["Sin cambios en las sesiones."],
        "expected_benefits": ["Objetivo esperado: modular la carga semanal según los datos actuales; su resultado se verificará después."],
        "potential_tradeoffs": ["Ajuste temporal respecto al plan base."],
        "limitations": list(proposal.get("limitations") or []),
        "confidence": proposal["confidence_level"],
        "alternatives": ["Mantener intensidad aeróbica suave dentro de los límites."],
        "source_mode": "gemini_live",
    }
    data.update(overrides)
    return data


def _mock_genai_with_payload(payload_dict):
    fake_resp = MagicMock()
    fake_resp.text = json.dumps(payload_dict, ensure_ascii=False)
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = fake_resp
    fake_genai = MagicMock()
    fake_genai.Client.return_value = fake_client
    return fake_genai, fake_client


class TestAdaptiveCoach(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_api_key = os.environ.get("GEMINI_API_KEY")

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_adaptive_coach.db"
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

    def test_01_hold_plan_explanation(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=0.5))
        self.assertEqual(prop["decision"]["allowed_action"], "HOLD_PLAN")
        fake_genai, _ = _mock_genai_with_payload(_valid_gemini_payload(prop))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "gemini_live")
        self.assertEqual(res["proposal_id"], prop["proposal_uuid"])

    def test_02_increase_volume_moderate_explanation(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        self.assertEqual(prop["decision"]["allowed_action"], "INCREASE_VOLUME_MODERATE")
        fake_genai, _ = _mock_genai_with_payload(_valid_gemini_payload(prop))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "gemini_live")
        self.assertGreater(len(res["changes_explanation"]), 0)

    def test_03_reduce_volume_explanation(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
            consecutive_build_weeks=3,
        )
        self.assertEqual(prop["decision"]["allowed_action"], "REDUCE_VOLUME")
        fake_genai, _ = _mock_genai_with_payload(_valid_gemini_payload(prop))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "gemini_live")

    def test_04_distinguishes_preventive_deload_from_demonstrated_fatigue(self):
        # Preventive deload (4 build weeks, favorable readiness, ATL <= CTL)
        prop_prev, ctx_prev = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        res_prev = adaptive_coach.explain_adaptive_proposal(prop_prev, context_v1=ctx_prev, use_gemini=False, use_cache=False)
        self.assertIn("preventiva", res_prev["summary"].lower())
        self.assertEqual(res_prev["confidence"], "media")

        # If Gemini misrepresents preventive deload as demonstrated acute fatigue -> rejected to fallback
        bad_payload = _valid_gemini_payload(prop_prev, summary="Descarga por fatiga aguda demostrada en el atleta.")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res_fb = adaptive_coach.explain_adaptive_proposal(prop_prev, context_v1=ctx_prev, use_cache=False)
        self.assertEqual(res_fb["source_mode"], "deterministic_fallback_on_error")

    def test_05_abstention_explanation_never_prescribes(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=0))
        self.assertTrue(prop["decision"]["abstained"])
        bad_payload = _valid_gemini_payload(prop, summary="Aunque falten datos, haz series 5x1000m esta semana.")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertIn("abstiene", res["summary"].lower())

    def test_06_gemini_cannot_modify_bounds(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
            consecutive_build_weeks=3,
        )
        # allow_high_intensity is False -> Gemini proposing high intensity intervals in alternatives is rejected
        bad_payload = _valid_gemini_payload(prop, alternatives=["Añade series o intervalos Z4 para compensar."])
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_07_gemini_cannot_modify_percentages(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        bad_payload = _valid_gemini_payload(prop, summary="Subimos el volumen un +35% esta semana.")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_08_gemini_cannot_add_sessions_or_unknown_dates(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        bad_payload = _valid_gemini_payload(prop, changes_explanation=["Sesión extra añadida el 2026-12-25 de 15 km."])
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_09_gemini_cannot_invent_metrics(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        bad_payload = _valid_gemini_payload(prop, evidence_interpretation="Tu eficiencia subió +42.5% según el umbral.")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_10_wrong_source_data_hash_rejected_to_fallback(self):
        prop, ctx = _build_real_proposal()
        bad_payload = _valid_gemini_payload(prop, source_data_hash="wrong_hash_000")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertEqual(res["source_data_hash"], prop["source_data_hash"])

    def test_11_wrong_proposal_id_rejected_to_fallback(self):
        prop, ctx = _build_real_proposal()
        bad_payload = _valid_gemini_payload(prop, proposal_id="other-uuid-999")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertEqual(res["proposal_id"], prop["proposal_uuid"])

    def test_12_invalid_gemini_json_rejected(self):
        prop, ctx = _build_real_proposal()
        fake_resp = MagicMock()
        fake_resp.text = "{not-valid-json"
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = fake_resp
        fake_genai = MagicMock()
        fake_genai.Client.return_value = fake_client

        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_13_gemini_exception_triggers_deterministic_fallback(self):
        prop, ctx = _build_real_proposal()
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("Gemini API timeout")
        fake_genai = MagicMock()
        fake_genai.Client.return_value = fake_client

        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertTrue(any("timeout" in l.lower() for l in res["limitations"]))

    def test_14_cache_and_idempotency_avoid_duplicate_gemini_calls(self):
        prop, ctx = _build_real_proposal()
        fake_genai, fake_client = _mock_genai_with_payload(_valid_gemini_payload(prop))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            r1 = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=True)
            r2 = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=True)

        self.assertFalse(r1["cache_hit"])
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(fake_client.models.generate_content.call_count, 1)

    def test_15_separates_hypotheses_from_facts(self):
        prop, ctx = _build_real_proposal()
        bad_payload = _valid_gemini_payload(prop, expected_benefits=["Este ajuste garantiza al 100% que bajarás tu marca."])
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_16_confidence_preserved_from_deterministic_engine(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        self.assertEqual(prop["confidence_level"], "media")
        # Gemini tries to upgrade confidence to 'alta' -> rejected
        bad_payload = _valid_gemini_payload(prop, confidence="alta")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertEqual(res["confidence"], "media")

    def test_17_obsolete_proposals_never_mutated_and_flagged(self):
        prop, ctx = _build_real_proposal(status="invalid")
        prop_snapshot = copy.deepcopy(prop)
        fake_genai, fake_client = _mock_genai_with_payload(_valid_gemini_payload(prop))
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)

        self.assertEqual(prop, prop_snapshot)
        self.assertEqual(prop["status"], "invalid")
        self.assertEqual(res["source_mode"], "deterministic_preview")
        self.assertEqual(res["proposal_status"], "invalid")
        self.assertIn("stale_warning", res)
        self.assertEqual(fake_client.models.generate_content.call_count, 0)

    def test_18_evidences_and_explanation_consistency(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_gemini=False, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_preview")
        self.assertIn("CTL=45.0", res["evidence_interpretation"])
        self.assertEqual(res["rules_version"], prop["rules_version"])
        self.assertEqual(res["source_data_hash"], prop["source_data_hash"])

    def test_19_benefits_formulated_as_objectives_not_guaranteed_results(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_gemini=False, use_cache=False)
        joined = " ".join(res["expected_benefits"]).lower()
        self.assertIn("objetivo esperado", joined)
        self.assertNotIn("garantiza", joined)

    def test_20_rejects_supercompensation_claims_without_evidence(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        bad_payload = _valid_gemini_payload(prop, expected_benefits=["Esta descarga producirá supercompensación automática."])
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertNotIn("supercompensación", " ".join(res["expected_benefits"]).lower())

    def test_21_rejects_injury_prevention_claims_without_evidence(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=48.0, tsb=-3.0, readiness_estado="descanso_recomendado"),
            consecutive_build_weeks=3,
        )
        bad_payload = _valid_gemini_payload(prop, expected_benefits=["Previene lesiones musculares en las próximas semanas."])
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertNotIn("previene lesiones", " ".join(res["expected_benefits"]).lower())

    def test_22_interprets_evidences_without_inventing_metrics(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_gemini=False, use_cache=False)
        self.assertIn("ATL <= CTL", res["evidence_interpretation"])
        self.assertIn("preventiva", res["evidence_interpretation"].lower())

        bad_payload = _valid_gemini_payload(prop, evidence_interpretation="Tu VO2max subió a 58 ml/kg/min.")
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res_bad = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res_bad["source_mode"], "deterministic_fallback_on_error")

    def test_23_individual_session_changes_explanation(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_gemini=False, use_cache=False)
        self.assertEqual(len(res["changes_explanation"]), len(prop["diffs"]))
        self.assertTrue(any("Series 5x1000m" in c and "50 min" in c for c in res["changes_explanation"]))

    def test_24_rejects_generic_changes_explanation(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        bad_payload = _valid_gemini_payload(
            prop,
            changes_explanation=[f"{d.get('dia')}: ajuste registrado." for d in prop["diffs"]],
        )
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

    def test_25_coherence_between_rule_decision_proposal_and_explanation(self):
        prop, ctx = _build_real_proposal(ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0))
        bad_payload = _valid_gemini_payload(
            prop,
            summary="Mantenemos el plan sin cambios.",
            decision_explanation="Regla desconocida sin relación.",
        )
        fake_genai, _ = _mock_genai_with_payload(bad_payload)
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        self.assertIn(prop["triggered_rule_id"], res["decision_explanation"])

    def test_26_deterministic_fallback_uses_prudent_non_causal_language(self):
        prop, ctx = _build_real_proposal(
            ctx=_base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable"),
            consecutive_build_weeks=4,
        )
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("Network error")
        fake_genai = MagicMock()
        fake_genai.Client.return_value = fake_client
        with patch.object(adaptive_coach, "genai", fake_genai), patch.object(adaptive_coach, "HAS_GENAI", True):
            res = adaptive_coach.explain_adaptive_proposal(prop, context_v1=ctx, use_cache=False)
        self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")
        benefits_txt = " ".join(res["expected_benefits"]).lower()
        for forbidden in ("supercompensación", "previene lesiones", "reduce la sobrecarga", "garantiza"):
            self.assertNotIn(forbidden, benefits_txt)


if __name__ == "__main__":
    unittest.main()
