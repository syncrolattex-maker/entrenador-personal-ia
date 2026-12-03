"""
tests/test_adaptive_rules.py — Comprehensive unit tests for Subphase 6.1 (adaptive_rules.py).
Uses synthetic, controlled GeminiCoachContextV1 payloads with zero Garmin or Gemini dependencies.
"""
import unittest

import adaptive_rules as ar


def _base_ctx(
    *,
    ctl=35.0,
    atl=32.0,
    tsb=3.0,
    load_avail=True,
    load_q="high",
    acts_6w=12,
    dist_pct=5.0,
    ef_status="ok",
    ef_comparable=True,
    ef_pct=3.5,
    sleep_h=7.4,
    hrv_ms=52.0,
    readiness_estado="favorable",
    threshold_sec=285.0,
    well_present=True,
    checkin=None,
):
    well = None
    if well_present:
        well = {
            "fecha": "2026-12-03",
            "day_status": "complete",
            "sleep_hours": sleep_h,
            "resting_hr": 50,
            "hrv_ms": hrv_ms,
            "readiness": {"estado": readiness_estado, "score": 80, "motivos": []},
            "checkin_subjetivo": checkin,
        }
    return {
        "schema_version": "gemini_coach_context_v1",
        "reference_date": "2026-12-03",
        "perfil_y_objetivos": {
            "edad": 43,
            "umbral_ritmo_sec_per_km": threshold_sec,
            "carrera_objetivo": {"nombre": "10K Valencia", "fecha": "2027-01-10"},
        },
        "ultimas_6_semanas": {
            "activities_count": acts_6w,
            "distance_km": 120.0 if acts_6w > 0 else None,
            "duration_min": 600.0 if acts_6w > 0 else None,
        },
        "comparacion_6_semanas_anteriores": {
            "sample_quality": "reliable" if acts_6w > 0 else "insufficient",
            "deltas": {"distance_pct": dist_pct} if acts_6w > 0 else None,
        },
        "carga_y_recuperacion": {
            "ctl": ctl,
            "atl": atl,
            "tsb": tsb,
            "disponible": load_avail,
            "sample_quality": load_q,
        },
        "eficiencia_aerobica": {
            "status": ef_status,
            "comparable": ef_comparable,
            "ef_change_pct": ef_pct,
        },
        "sueno_y_bienestar": well,
    }


class TestAdaptiveRulesEngine(unittest.TestCase):
    def test_01_insufficient_data_abstains(self):
        ctx = _base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=0)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.triggered_rule_id, "R0_DATA_GATE")
        self.assertEqual(dec.allowed_action, "ABSTAIN_INSUFFICIENT_DATA")
        self.assertTrue(dec.abstained)
        self.assertEqual(dec.confidence, "baja")

    def test_02_adequate_load_without_ef_gain_holds_plan(self):
        ctx = _base_ctx(ef_status="insufficient_sample", ef_comparable=False, ef_pct=None)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.triggered_rule_id, "R5_CONTROLLED_PROGRESSION")
        self.assertEqual(dec.allowed_action, "HOLD_PLAN")
        self.assertEqual(dec.recommended_volume_delta_pct, 0.0)

    def test_03_acute_overload_swaps_or_rests(self):
        ctx = _base_ctx(ctl=30.0, atl=52.0, tsb=-22.0, readiness_estado="precaucion", sleep_h=5.4)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.triggered_rule_id, "R2_ACUTE_OVERLOAD")
        self.assertIn(dec.allowed_action, ("SWAP_HARD_TO_EASY", "RECOMMEND_REST"))
        self.assertFalse(dec.bounds.allow_high_intensity)
        self.assertLessEqual(dec.bounds.max_volume_delta_pct, 0.0)

    def test_04_accumulated_fatigue_reduces_volume_or_intensity(self):
        ctx = _base_ctx(ctl=35.0, atl=47.0, tsb=-12.0, readiness_estado="normal", dist_pct=25.0, ef_pct=-3.2)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.triggered_rule_id, "R3_FATIGUE_CAUTION")
        self.assertIn(dec.allowed_action, ("REDUCE_VOLUME", "REDUCE_INTENSITY"))
        self.assertFalse(dec.bounds.allow_high_intensity)

    def test_05_deload_cycle_after_three_build_weeks(self):
        ctx = _base_ctx(ctl=38.0, atl=41.0, tsb=-3.0, readiness_estado="normal")
        dec = ar.evaluate_adaptive_rules(ctx, consecutive_build_weeks=3)
        self.assertEqual(dec.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(dec.allowed_action, "REDUCE_VOLUME")
        self.assertLess(dec.recommended_volume_delta_pct, 0.0)

    def test_06_controlled_progression_respects_ceiling(self):
        ctx = _base_ctx(ctl=40.0, atl=38.0, tsb=2.0, ef_pct=4.0, readiness_estado="favorable")
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.triggered_rule_id, "R5_CONTROLLED_PROGRESSION")
        self.assertEqual(dec.allowed_action, "INCREASE_VOLUME_MODERATE")
        self.assertGreater(dec.recommended_volume_delta_pct, 0.0)
        self.assertLessEqual(dec.recommended_volume_delta_pct, ar.MAX_WEEKLY_VOLUME_INCREASE_PCT)
        self.assertLessEqual(dec.bounds.max_volume_delta_pct, 10.0)

    def test_07_low_continuity_swaps_hard_to_easy(self):
        ctx = _base_ctx(acts_6w=2, load_q="medium")
        dec = ar.evaluate_adaptive_rules(ctx, days_since_last_activity=6)
        self.assertEqual(dec.triggered_rule_id, "R6_LOW_CONTINUITY")
        self.assertEqual(dec.allowed_action, "SWAP_HARD_TO_EASY")
        self.assertFalse(dec.bounds.allow_high_intensity)

    def test_08_pain_communicated_blocks_progression_without_medical_diagnosis(self):
        ctx = _base_ctx()
        dec = ar.evaluate_adaptive_rules(ctx, athlete_report={"pain": True, "physical_discomfort": "molestia tendón Aquiles"})
        self.assertEqual(dec.triggered_rule_id, "R1_PAIN_OR_ILLNESS")
        self.assertTrue(dec.abstained)
        self.assertFalse(dec.bounds.allow_high_intensity)
        self.assertEqual(dec.bounds.max_volume_delta_pct, 0.0)
        self.assertEqual(dec.bounds.max_quality_sessions_per_week, 0)

    def test_09_illness_communicated_blocks_progression(self):
        ctx = _base_ctx()
        dec = ar.evaluate_adaptive_rules(ctx, athlete_report={"illness": True})
        self.assertEqual(dec.triggered_rule_id, "R1_PAIN_OR_ILLNESS")
        self.assertTrue(dec.abstained)
        self.assertFalse(dec.bounds.allow_high_intensity)

    def test_10_and_11_missing_sleep_and_hrv_never_assumed_recovered(self):
        ctx = _base_ctx(sleep_h=None, hrv_ms=None)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.signal_quality.sleep, "unavailable")
        self.assertEqual(dec.signal_quality.hrv, "unavailable")
        self.assertEqual(dec.confidence, "media")
        self.assertTrue(any("sueño" in l.lower() for l in dec.limitations))
        self.assertTrue(any("hrv" in l.lower() for l in dec.limitations))

    def test_12_missing_threshold_pace_forces_rpe_only(self):
        ctx = _base_ctx(threshold_sec=None)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.signal_quality.threshold_pace, "unavailable")
        self.assertTrue(dec.bounds.require_rpe_only)
        self.assertTrue(any("umbral" in l.lower() for l in dec.limitations))

    def test_13_contradictory_signals_prevent_progression(self):
        # Favorable readiness vs negative efficiency drop
        ctx = _base_ctx(readiness_estado="favorable", ef_pct=-4.0, tsb=-2.0)
        dec = ar.evaluate_adaptive_rules(ctx)
        self.assertEqual(dec.allowed_action, "HOLD_PLAN")
        self.assertEqual(dec.confidence, "baja")
        self.assertEqual(dec.bounds.max_volume_delta_pct, 0.0)

    def test_14_null_values_distinguished_from_real_zero(self):
        # Zero TSB (real 0.0) with available load is valid; None TSB is unavailable
        ctx_zero = _base_ctx(ctl=30.0, atl=30.0, tsb=0.0, ef_pct=0.0)
        dec_zero = ar.evaluate_adaptive_rules(ctx_zero)
        self.assertFalse(dec_zero.abstained)

        ctx_null = _base_ctx(ctl=0.0, atl=0.0, tsb=None, load_avail=True, load_q="high")
        dec_null = ar.evaluate_adaptive_rules(ctx_null)
        self.assertTrue(dec_null.abstained)
        self.assertEqual(dec_null.triggered_rule_id, "R0_DATA_GATE")

    def test_15_concurrent_rules_respect_explicit_priority(self):
        # Pain + Acute Overload + Deload + Low Continuity -> R1_PAIN_OR_ILLNESS wins
        ctx = _base_ctx(ctl=25.0, atl=45.0, tsb=-20.0, readiness_estado="precaucion", sleep_h=5.0, acts_6w=2)
        dec_pain = ar.evaluate_adaptive_rules(
            ctx,
            athlete_report={"pain": True},
            consecutive_build_weeks=4,
            days_since_last_activity=6,
        )
        self.assertEqual(dec_pain.triggered_rule_id, "R1_PAIN_OR_ILLNESS")

        # Without pain: R2_ACUTE_OVERLOAD beats R4_DELOAD_CYCLE and R6_LOW_CONTINUITY
        dec_overload = ar.evaluate_adaptive_rules(ctx, consecutive_build_weeks=4, days_since_last_activity=6)
        self.assertEqual(dec_overload.triggered_rule_id, "R2_ACUTE_OVERLOAD")

    def test_16_and_17_max_progression_ceiling_and_reproducibility(self):
        ctx = _base_ctx(ctl=45.0, atl=42.0, tsb=3.0, ef_pct=6.0)
        d1 = ar.evaluate_adaptive_rules(ctx).to_dict()
        d2 = ar.evaluate_adaptive_rules(ctx).to_dict()
        self.assertEqual(d1, d2)
        self.assertLessEqual(d1["bounds"]["max_volume_delta_pct"], 10.0)
        self.assertLessEqual(d1["recommended_volume_delta_pct"], 10.0)

    def test_18_r4_deload_readiness_classification_and_edge_cases(self):
        # 1. Readiness favorable + 3 build weeks + ATL <= CTL -> does NOT force deload
        ctx_fav = _base_ctx(ctl=40.0, atl=38.0, tsb=2.0, readiness_estado="favorable")
        dec_fav = ar.evaluate_adaptive_rules(ctx_fav, consecutive_build_weeks=3)
        self.assertNotEqual(dec_fav.triggered_rule_id, "R4_DELOAD_CYCLE")

        # 2 & 7. Valid unfavorable readiness ('descanso_recomendado') + 3 build weeks -> R4_DELOAD_CYCLE (-20% bound proposal)
        ctx_unfav = _base_ctx(ctl=40.0, atl=39.0, tsb=1.0, readiness_estado="descanso_recomendado")
        dec_unfav = ar.evaluate_adaptive_rules(ctx_unfav, consecutive_build_weeks=3)
        self.assertEqual(dec_unfav.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(dec_unfav.allowed_action, "REDUCE_VOLUME")
        self.assertEqual(dec_unfav.recommended_volume_delta_pct, -20.0)
        self.assertEqual(dec_unfav.bounds.min_volume_delta_pct, -30.0)
        self.assertEqual(dec_unfav.bounds.max_volume_delta_pct, -10.0)

        # 3 & 9. Missing readiness (well_present=False) WITHOUT 3 build weeks -> NO deload
        ctx_absent = _base_ctx(well_present=False)
        dec_absent = ar.evaluate_adaptive_rules(ctx_absent, consecutive_build_weeks=2)
        self.assertNotEqual(dec_absent.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(ar._classify_readiness_state(ctx_absent["sueno_y_bienestar"], {}), "unknown")

        # 4. Null readiness (estado=None) WITHOUT 3 build weeks -> classified unknown, NO deload
        ctx_null_r = _base_ctx(readiness_estado=None)
        dec_null_r = ar.evaluate_adaptive_rules(ctx_null_r, consecutive_build_weeks=1)
        self.assertNotEqual(dec_null_r.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(
            ar._classify_readiness_state(ctx_null_r["sueno_y_bienestar"], ctx_null_r["sueno_y_bienestar"]["readiness"]),
            "unknown",
        )

        # 5. Insufficient-quality readiness (day_status='unavailable' or confianza='baja') -> classified unknown
        ctx_low_q = _base_ctx(readiness_estado="precaucion")
        ctx_low_q["sueno_y_bienestar"]["day_status"] = "unavailable"
        self.assertEqual(
            ar._classify_readiness_state(ctx_low_q["sueno_y_bienestar"], ctx_low_q["sueno_y_bienestar"]["readiness"]),
            "unknown",
        )
        ctx_low_conf = _base_ctx(readiness_estado="favorable")
        ctx_low_conf["sueno_y_bienestar"]["readiness"]["confianza"] = "baja"
        self.assertEqual(
            ar._classify_readiness_state(ctx_low_conf["sueno_y_bienestar"], ctx_low_conf["sueno_y_bienestar"]["readiness"]),
            "unknown",
        )

        # 6. 3 build weeks with unknown readiness + valid load -> independent condition triggers R4 (-15% proposal, media confidence)
        dec_3w_unk = ar.evaluate_adaptive_rules(ctx_absent, consecutive_build_weeks=3)
        self.assertEqual(dec_3w_unk.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(dec_3w_unk.confidence, "media")
        self.assertEqual(dec_3w_unk.recommended_volume_delta_pct, -15.0)
        self.assertTrue(any("sueño" in l.lower() for l in dec_3w_unk.limitations))

        # 8. 3 build weeks with insufficient load data -> R0_DATA_GATE abstains, NOT R4_DELOAD_CYCLE
        ctx_insuf_load = _base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=1)
        dec_insuf = ar.evaluate_adaptive_rules(ctx_insuf_load, consecutive_build_weeks=3)
        self.assertEqual(dec_insuf.triggered_rule_id, "R0_DATA_GATE")
        self.assertTrue(dec_insuf.abstained)

    def test_19_preventive_deload_and_confidence_distinction(self):
        # 4 build weeks with favorable readiness and ATL <= CTL -> preventive deload, confidence 'media' (NOT 'alta')
        ctx_fav_4w = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, readiness_estado="favorable")
        dec_prev = ar.evaluate_adaptive_rules(ctx_fav_4w, consecutive_build_weeks=4)
        self.assertEqual(dec_prev.triggered_rule_id, "R4_DELOAD_CYCLE")
        self.assertEqual(dec_prev.recommended_volume_delta_pct, -15.0)
        self.assertEqual(dec_prev.confidence, "media")
        self.assertTrue(any("preventiva" in l.lower() for l in dec_prev.limitations))

        # Insufficient data -> confidence is ALWAYS 'baja', never 'alta'
        ctx_no_load = _base_ctx(ctl=None, atl=None, tsb=None, load_avail=False, load_q="insufficient", acts_6w=0)
        dec_no_load = ar.evaluate_adaptive_rules(ctx_no_load)
        self.assertEqual(dec_no_load.confidence, "baja")
        self.assertTrue(dec_no_load.abstained)

        # Single caution signal (only readiness='precaucion', no ATL>CTL, no EF drop) -> confidence 'media'
        ctx_single = _base_ctx(ctl=45.0, atl=43.0, tsb=2.0, readiness_estado="precaucion")
        dec_single = ar.evaluate_adaptive_rules(ctx_single)
        self.assertEqual(dec_single.triggered_rule_id, "R3_FATIGUE_CAUTION")
        self.assertEqual(dec_single.confidence, "media")


if __name__ == "__main__":
    unittest.main()
