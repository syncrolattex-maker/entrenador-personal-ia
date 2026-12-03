"""
Unit tests for adaptive_plan.py (Subphase 6.2).
Covers deterministic proposal generation, bounds enforcement, immutability,
reproducibility, and plan hashing without touching Garmin or the real calendar.
"""
import copy
import unittest

from adaptive_plan import build_adaptive_proposal, compute_plan_hash
from adaptive_rules import ActionBounds, AdaptiveDecision, RULES_VERSION


def _sample_weekly_plan():
    return {
        "semana_inicio": "2026-11-30",
        "semana_fin": "2026-12-06",
        "plan_type": "Base",
        "locked": True,
        "objetivo_km_carrera": 32.0,
        "goals": [{"nombre": "10K Primavera", "fecha": "2027-03-15", "distancia": "10K"}],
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
                "titulo": "Series 5x1000m",
                "detalle": "Ritmo umbral 4:45/km",
                "opcional": False,
                "duracion_min": 50,
                "distancia_km": 9.0,
                "zona_objetivo": "Z4",
                "completado": False,
                "cancelado": False,
            },
            {
                "dia": "Miércoles",
                "fecha": "2026-12-02",
                "es_hoy": False,
                "tipo": "Carrera",
                "titulo": "Rodaje Aeróbico",
                "detalle": "Ritmo suave 5:45/km",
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
                "titulo": "Tempo Sostenido",
                "detalle": "25 min a ritmo umbral",
                "opcional": False,
                "duracion_min": 45,
                "distancia_km": 8.5,
                "zona_objetivo": "Z4",
                "completado": False,
                "cancelado": False,
            },
            {
                "dia": "Viernes",
                "fecha": "2026-12-04",
                "es_hoy": False,
                "tipo": "Fuerza",
                "titulo": "Fuerza Tren Inferior",
                "detalle": "Mancuernas 5 kg + bandas",
                "opcional": True,
                "duracion_min": 30,
                "distancia_km": 0.0,
                "zona_objetivo": "Z2",
                "completado": False,
                "cancelado": False,
            },
            {
                "dia": "Sábado",
                "fecha": "2026-12-05",
                "es_hoy": False,
                "tipo": "Carrera",
                "titulo": "Tirada Larga",
                "detalle": "Rodaje Z2",
                "opcional": False,
                "duracion_min": 70,
                "distancia_km": 12.0,
                "zona_objetivo": "Z2",
                "completado": False,
                "cancelado": False,
            },
            {
                "dia": "Domingo",
                "fecha": "2026-12-06",
                "es_hoy": False,
                "tipo": "Carrera",
                "titulo": "Rodaje Recuperación",
                "detalle": "Muy suave",
                "opcional": False,
                "duracion_min": 30,
                "distancia_km": 5.0,
                "zona_objetivo": "Z1-Z2",
                "completado": False,
                "cancelado": False,
            },
        ],
    }


def _make_decision(
    action="HOLD_PLAN",
    rule_id="R5_HOLD",
    *,
    max_vol=0.0,
    min_vol=0.0,
    rec_vol=0.0,
    allow_high=True,
    require_rpe=False,
    max_quality=2,
    abstained=False,
    abstention_reason=None,
    confidence="alta",
):
    return AdaptiveDecision(
        rules_version=RULES_VERSION,
        reference_date="2026-12-03",
        triggered_rule_id=rule_id,
        allowed_action=action,
        bounds=ActionBounds(
            max_volume_delta_pct=max_vol,
            min_volume_delta_pct=min_vol,
            allow_high_intensity=allow_high,
            require_rpe_only=require_rpe,
            max_quality_sessions_per_week=max_quality,
        ),
        abstained=abstained,
        abstention_reason=abstention_reason,
        confidence=confidence,
        reasons=[f"Regla {rule_id} activada"],
        evidences=["ACWR=1.05", "Readiness=favorable"],
        limitations=[],
        recommended_volume_delta_pct=rec_vol,
    )


def _sample_context(threshold_pace_sec=285.0):
    return {
        "schema_version": "GeminiCoachContextV1",
        "context_hash": "ctx_hash_abc123",
        "reference_date": "2026-12-03",
        "athlete_profile": {"threshold_pace_sec_km": threshold_pace_sec},
    }


class TestAdaptivePlan(unittest.TestCase):
    def test_01_hold_plan_produces_zero_diffs(self):
        plan = _sample_weekly_plan()
        decision = _make_decision("HOLD_PLAN", "R5_HOLD", max_vol=0.0, min_vol=0.0, rec_vol=0.0)
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertEqual(proposal["status"], "proposed")
        self.assertEqual(proposal["decision"]["allowed_action"], "HOLD_PLAN")
        self.assertEqual(proposal["diffs"], [])
        self.assertEqual(proposal["volume_delta_pct"], 0.0)
        self.assertEqual(proposal["proposed_plan"]["dias"], plan["dias"])

    def test_02_increase_volume_moderate_bounded(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=8.0,
            min_vol=0.0,
            rec_vol=7.5,
            max_quality=2,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertTrue(proposal["applicable"])
        self.assertGreater(len(proposal["diffs"]), 0)
        self.assertGreater(proposal["volume_delta_pct"], 0.0)
        self.assertLessEqual(proposal["volume_delta_pct"], 8.0)
        # Completed Lunes (Descanso) must remain untouched
        self.assertEqual(proposal["proposed_plan"]["dias"][0], plan["dias"][0])

    def test_03_reduce_volume_decreases_pending_sessions(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "REDUCE_VOLUME",
            "R4_DELOAD_CYCLE",
            max_vol=0.0,
            min_vol=-25.0,
            rec_vol=-20.0,
            allow_high=False,
            max_quality=1,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertTrue(proposal["applicable"])
        self.assertLess(proposal["volume_delta_pct"], 0.0)
        self.assertGreaterEqual(proposal["volume_delta_pct"], -25.0)
        self.assertGreater(len(proposal["diffs"]), 0)

    def test_04_reduce_intensity_softens_quality_sessions(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "REDUCE_INTENSITY",
            "R3_FATIGUE_CAUTION",
            max_vol=0.0,
            min_vol=-15.0,
            rec_vol=-10.0,
            allow_high=False,
            max_quality=1,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertTrue(proposal["applicable"])
        self.assertGreater(len(proposal["diffs"]), 0)
        zones = [d["zona_objetivo"] for d in proposal["proposed_plan"]["dias"] if d["tipo"] == "Carrera"]
        for z in zones:
            self.assertNotIn("Z4", z)
            self.assertNotIn("Z5", z)

    def test_05_swap_hard_to_easy_converts_hard_sessions(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "SWAP_HARD_TO_EASY",
            "R2_ACUTE_OVERLOAD",
            max_vol=0.0,
            min_vol=-20.0,
            rec_vol=-15.0,
            allow_high=False,
            max_quality=0,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertTrue(proposal["applicable"])
        hard_remaining = [
            d for d in proposal["proposed_plan"]["dias"]
            if not d.get("completado") and not d.get("cancelado") and d.get("zona_objetivo") == "Z4"
        ]
        self.assertEqual(hard_remaining, [])
        self.assertGreater(len(proposal["diffs"]), 0)

    def test_06_abstain_insufficient_data_makes_no_changes(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "ABSTAIN_INSUFFICIENT_DATA",
            "R0_DATA_GATE",
            abstained=True,
            abstention_reason="Datos insuficientes de carga y bienestar.",
            confidence="baja",
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(None), created_at="2026-12-03T10:00:00Z")

        self.assertFalse(proposal["applicable"])
        self.assertEqual(proposal["diffs"], [])
        self.assertEqual(proposal["volume_delta_pct"], 0.0)
        self.assertIsNone(proposal["proposed_plan"])

    def test_07_volume_ceiling_never_exceeds_10_percent(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=25.0,  # even if bounds accidentally passed higher
            min_vol=0.0,
            rec_vol=22.0,
            max_quality=2,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertLessEqual(proposal["volume_delta_pct"], 10.0)

    def test_08_max_quality_sessions_per_week_enforced(self):
        plan = _sample_weekly_plan()  # has 2 quality sessions: Martes (Series) & Jueves (Tempo)
        decision = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=5.0,
            min_vol=0.0,
            rec_vol=5.0,
            allow_high=True,
            max_quality=1,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        quality_days = [
            d for d in proposal["proposed_plan"]["dias"]
            if any(tok in f"{d.get('titulo', '')} {d.get('zona_objetivo', '')}".lower() for tok in ("series", "tempo", "z4"))
        ]
        self.assertLessEqual(len(quality_days), 1)

    def test_09_require_rpe_only_when_threshold_pace_missing(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=6.0,
            min_vol=0.0,
            rec_vol=5.0,
            require_rpe=True,
            max_quality=2,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(None), created_at="2026-12-03T10:00:00Z")

        # Adjusted sessions should guide by RPE rather than prescribing pace targets
        self.assertGreater(len(proposal["diffs"]), 0)
        for diff in proposal["diffs"]:
            after = diff.get("after", {})
            zona = str(after.get("zona_objetivo", ""))
            self.assertIn("RPE", zona.upper())

    def test_10_original_plan_is_immutable(self):
        plan = _sample_weekly_plan()
        plan_snapshot = copy.deepcopy(plan)
        decision = _make_decision(
            "REDUCE_VOLUME",
            "R4_DELOAD_CYCLE",
            max_vol=0.0,
            min_vol=-20.0,
            rec_vol=-15.0,
            allow_high=False,
            max_quality=1,
        )
        proposal = build_adaptive_proposal(plan, decision, _sample_context(), created_at="2026-12-03T10:00:00Z")

        self.assertEqual(plan, plan_snapshot)
        self.assertEqual(proposal["original_plan"], plan_snapshot)
        self.assertEqual(proposal["original_plan_hash"], compute_plan_hash(plan_snapshot))

    def test_11_reproducible_snapshot_identical_hashes_and_ids(self):
        plan = _sample_weekly_plan()
        decision = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=8.0,
            min_vol=0.0,
            rec_vol=6.0,
        )
        ctx = _sample_context()
        p1 = build_adaptive_proposal(plan, decision, ctx, athlete_id="aaron", created_at="2026-12-03T10:00:00Z")
        p2 = build_adaptive_proposal(plan, decision, ctx, athlete_id="aaron", created_at="2026-12-03T10:00:00Z")

        self.assertEqual(p1["proposal_uuid"], p2["proposal_uuid"])
        self.assertEqual(p1["idempotency_key"], p2["idempotency_key"])
        self.assertEqual(p1["original_plan_hash"], p2["original_plan_hash"])
        self.assertEqual(p1["source_data_hash"], p2["source_data_hash"])
        self.assertEqual(p1["diffs"], p2["diffs"])

    def test_12_compute_plan_hash_detects_plan_changes(self):
        plan_a = _sample_weekly_plan()
        plan_b = copy.deepcopy(plan_a)
        plan_b["dias"][2]["distancia_km"] = 11.5

        self.assertNotEqual(compute_plan_hash(plan_a), compute_plan_hash(plan_b))

    def test_13_source_data_hash_reflects_real_context_and_ignores_volatile(self):
        plan = _sample_weekly_plan()
        dec = _make_decision("HOLD_PLAN", "R5_CONTROLLED_PROGRESSION")
        ctx_a = {
            "schema_version": "GeminiCoachContextV1",
            "reference_date": "2026-12-03",
            "carga_y_recuperacion": {"disponible": True, "ctl": 42.0, "atl": 44.0, "tsb": -2.0},
            "generated_at": "2026-12-03T10:00:00Z",
        }
        ctx_b = copy.deepcopy(ctx_a)
        ctx_b["generated_at"] = "2026-12-03T11:30:00Z"  # volatile only
        ctx_c = copy.deepcopy(ctx_a)
        ctx_c["carga_y_recuperacion"]["atl"] = 52.0  # real metric change

        p_a = build_adaptive_proposal(plan, dec, ctx_a, created_at="2026-12-03T10:00:00Z")
        p_b = build_adaptive_proposal(plan, dec, ctx_b, created_at="2026-12-03T10:00:00Z")
        p_c = build_adaptive_proposal(plan, dec, ctx_c, created_at="2026-12-03T10:00:00Z")

        self.assertEqual(p_a["source_data_hash"], p_b["source_data_hash"])
        self.assertEqual(p_a["idempotency_key"], p_b["idempotency_key"])
        self.assertNotEqual(p_a["source_data_hash"], p_c["source_data_hash"])
        self.assertNotEqual(p_a["idempotency_key"], p_c["idempotency_key"])

    def test_14_volume_delta_pct_excludes_strength_and_matches_cardio_cut(self):
        plan = _sample_weekly_plan()  # Fuerza on Viernes (30 min) is not scaled; cardio is 50+45+45+70+30 = 240 min
        dec = _make_decision(
            "REDUCE_VOLUME",
            "R4_DELOAD_CYCLE",
            max_vol=-10.0,
            min_vol=-30.0,
            rec_vol=-20.0,
            allow_high=False,
            max_quality=1,
        )
        p = build_adaptive_proposal(plan, dec, _sample_context(), created_at="2026-12-03T10:00:00Z")
        # Every cardio session (50,45,45,70,30) scaled by 0.8 -> (40,36,36,56,24) = 192 / 240 = -20.0%
        self.assertEqual(p["volume_delta_pct"], -20.0)

    def test_15_completed_canceled_and_race_days_remain_immutable(self):
        plan = _sample_weekly_plan()
        plan["dias"][2]["completado"] = True  # Miércoles completed
        plan["dias"][3]["cancelado"] = True   # Jueves canceled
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
        dec = _make_decision(
            "REDUCE_VOLUME",
            "R4_DELOAD_CYCLE",
            max_vol=-10.0,
            min_vol=-30.0,
            rec_vol=-20.0,
            allow_high=False,
            max_quality=0,
        )
        p = build_adaptive_proposal(plan, dec, _sample_context(), created_at="2026-12-03T10:00:00Z")
        prop_dias = p["proposed_plan"]["dias"]
        self.assertEqual(prop_dias[2], plan["dias"][2])
        self.assertEqual(prop_dias[3], plan["dias"][3])
        self.assertEqual(prop_dias[-1], plan["dias"][-1])

    def test_16_incomplete_session_without_duration_or_distance_not_invented(self):
        plan = {
            "semana_inicio": "2026-11-30",
            "semana_fin": "2026-12-06",
            "plan_type": "Base",
            "locked": True,
            "goals": [],
            "dias": [
                {
                    "dia": "Martes",
                    "fecha": "2026-12-01",
                    "es_hoy": False,
                    "tipo": "Carrera",
                    "titulo": "Rodaje sin datos",
                    "detalle": "Pendiente definir",
                    "opcional": False,
                    "duracion_min": None,
                    "distancia_km": None,
                    "zona_objetivo": "Z2",
                    "completado": False,
                    "cancelado": False,
                },
            ],
        }
        dec = _make_decision(
            "INCREASE_VOLUME_MODERATE",
            "R5_CONTROLLED_PROGRESSION",
            max_vol=8.0,
            min_vol=0.0,
            rec_vol=7.0,
        )
        p = build_adaptive_proposal(plan, dec, _sample_context(), created_at="2026-12-03T10:00:00Z")
        self.assertIsNone(p["proposed_plan"]["dias"][0]["duracion_min"])
        self.assertIsNone(p["proposed_plan"]["dias"][0]["distancia_km"])
        self.assertEqual(p["diffs"], [])
        self.assertFalse(p["applicable"])


if __name__ == "__main__":
    unittest.main()
