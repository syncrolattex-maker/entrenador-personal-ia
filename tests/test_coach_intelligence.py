"""
Tests for Phase 6.8 — Sports Intelligence, Hierarchy, Multi-Discipline Load,
Smart Progression, Competition Taper & Post-Race Recovery, and Historical Coherence.
"""
import copy
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import adaptive_coach
import adaptive_history
import adaptive_rules
import adaptive_service
import database
from tests.test_adaptive_plan import _sample_weekly_plan
from tests.test_adaptive_rules import _base_ctx


def _current_week_plan():
    plan = _sample_weekly_plan()
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    plan["semana_inicio"] = monday.isoformat()
    plan["semana_fin"] = (monday + timedelta(days=6)).isoformat()
    for idx, d in enumerate(plan["dias"]):
        d["fecha"] = (monday + timedelta(days=idx)).isoformat()
    return plan


class TestCoachSportsIntelligence68(unittest.TestCase):
    def test_hierarchy_pain_overrides_taper_and_progression(self):
        ctx = _base_ctx()
        ctx["perfil_y_objetivos"] = {
            "carrera_objetivo": {
                "nombre": "Maratón Sevilla",
                "fecha": (date.today() + timedelta(days=4)).isoformat(),
                "distancia_km": 42.2,
                "activo": True,
            }
        }
        dec = adaptive_rules.evaluate_adaptive_rules(
            ctx,
            athlete_report={"pain": True, "physical_discomfort": "molestia gemelo"},
            consecutive_build_weeks=4,
        )
        self.assertEqual(dec.triggered_rule_id, "R1_PAIN_OR_ILLNESS")
        self.assertTrue(dec.abstained)
        self.assertFalse(dec.bounds.allow_high_intensity)

    def test_conflict_resolution_fatigue_overrides_deload_and_taper(self):
        ctx = _base_ctx()
        ref_dt = date.fromisoformat(ctx["reference_date"])
        ctx["carga_y_recuperacion"].update({"ctl": 40.0, "atl": 56.0, "tsb": -16.0})
        ctx["sueno_y_bienestar"]["sleep_hours"] = 5.2
        ctx["perfil_y_objetivos"] = {
            "carrera_objetivo": {
                "nombre": "Media Maratón",
                "fecha": (ref_dt + timedelta(days=5)).isoformat(),
                "distancia_km": 21.1,
                "activo": True,
            }
        }
        dec = adaptive_rules.evaluate_adaptive_rules(ctx, consecutive_build_weeks=4, days_since_last_activity=1)
        self.assertEqual(dec.triggered_rule_id, "R2_ACUTE_OVERLOAD")
        discarded_ids = [d["rule_id"] for d in dec.discarded_rules]
        self.assertIn("R4_DELOAD_CYCLE", discarded_ids)
        self.assertIn("R7_RACE_TAPER", discarded_ids)
        self.assertIsNotNone(dec.conflict_resolution)

    def test_multi_discipline_load_does_not_mix_bike_km_with_run_goal(self):
        ctx = _base_ctx()
        ctx["distribucion_deportes"] = {
            "ultimas_6_semanas": {
                "Carrera": {"count": 12, "distance_km": 120.0, "duration_min": 660.0},
                "Ciclismo": {"count": 6, "distance_km": 300.0, "duration_min": 600.0},
                "Fuerza": {"count": 6, "distance_km": None, "duration_min": 180.0},
            }
        }
        ctx["perfil_y_objetivos"] = {
            "objetivos_semanales": {
                "goal_run_km": 25.0,
                "goal_bike_km": 50.0,
                "goal_strength_sessions": 2,
            }
        }
        dec = adaptive_rules.evaluate_adaptive_rules(ctx, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertIsNotNone(dec.sport_load_summary)
        self.assertEqual(dec.sport_load_summary["disciplines"]["Carrera"]["weekly_avg_km"], 20.0)
        self.assertEqual(dec.sport_load_summary["disciplines"]["Ciclismo"]["weekly_avg_km"], 50.0)
        self.assertTrue(any("Objetivo semanal carrera=25.0 km vs media 6s=20.0 km" in e for e in dec.evidences))
        self.assertTrue(any("Objetivo semanal ciclismo=50.0 km vs media 6s=50.0 km" in e for e in dec.evidences))

    def test_acwr_and_elevated_rhr_trigger_fatigue_caution(self):
        ctx = _base_ctx()
        ctx["carga_y_recuperacion"].update({"ctl": 30.0, "atl": 42.0, "tsb": -9.0})  # ACWR = 1.40
        ctx["sueno_y_bienestar"]["resting_hr"] = 60
        ctx["sueno_y_bienestar"]["baselines"] = {"resting_hr_baseline": 52}
        dec = adaptive_rules.evaluate_adaptive_rules(ctx, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertEqual(dec.triggered_rule_id, "R3_FATIGUE_CAUTION")
        self.assertTrue(any("ACWR" in e for e in dec.evidences))
        self.assertTrue(any("FC reposo elevada" in e for e in dec.evidences))

    def test_smart_progression_holds_when_goal_already_exceeded(self):
        ctx = _base_ctx()
        ctx["eficiencia_aerobica"] = {"status": "ok", "comparable": True, "ef_change_pct": 4.2}
        ctx["distribucion_deportes"] = {
            "ultimas_6_semanas": {
                "Carrera": {"count": 18, "distance_km": 240.0, "duration_min": 1200.0},  # 40 km/sem
            }
        }
        ctx["perfil_y_objetivos"] = {"objetivos_semanales": {"goal_run_km": 30.0}}
        dec = adaptive_rules.evaluate_adaptive_rules(ctx, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertEqual(dec.triggered_rule_id, "R5_CONTROLLED_PROGRESSION")
        self.assertEqual(dec.allowed_action, "HOLD_PLAN")
        self.assertIn("ya cubierto o superado", dec.reasons[0])

    def test_taper_scales_by_race_distance_and_post_race_recovery(self):
        # Marathon 12 days out -> 14-day taper window applies (-20%)
        ctx_m = _base_ctx()
        ref_m = date.fromisoformat(ctx_m["reference_date"])
        ctx_m["carga_y_recuperacion"].update({"ctl": 50.0, "atl": 48.0, "tsb": 2.0})
        ctx_m["perfil_y_objetivos"] = {
            "carrera_objetivo": {
                "nombre": "Maratón Valencia",
                "fecha": (ref_m + timedelta(days=12)).isoformat(),
                "distancia_km": 42.2,
                "activo": True,
            }
        }
        dec_m = adaptive_rules.evaluate_adaptive_rules(ctx_m, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertEqual(dec_m.triggered_rule_id, "R7_RACE_TAPER")
        self.assertEqual(dec_m.recommended_volume_delta_pct, -20.0)

        # Post-race 2 days after race -> -25% recovery
        ctx_post = _base_ctx()
        ref_post = date.fromisoformat(ctx_post["reference_date"])
        ctx_post["perfil_y_objetivos"] = {
            "carrera_objetivo": {
                "nombre": "10K",
                "fecha": (ref_post - timedelta(days=2)).isoformat(),
                "distancia_km": 10.0,
                "activo": True,
            }
        }
        dec_post = adaptive_rules.evaluate_adaptive_rules(ctx_post, consecutive_build_weeks=1, days_since_last_activity=2)
        self.assertEqual(dec_post.triggered_rule_id, "R7_RACE_TAPER")
        self.assertEqual(dec_post.recommended_volume_delta_pct, -25.0)
        self.assertFalse(dec_post.bounds.allow_high_intensity)

        # Missing race distance -> does not invent distance, notes limitation
        ctx_nodist = _base_ctx()
        ref_nd = date.fromisoformat(ctx_nodist["reference_date"])
        ctx_nodist["perfil_y_objetivos"] = {
            "carrera_objetivo": {
                "nombre": "Carrera Popular",
                "fecha": (ref_nd + timedelta(days=3)).isoformat(),
                "distancia_km": None,
                "activo": True,
            }
        }
        dec_nd = adaptive_rules.evaluate_adaptive_rules(ctx_nodist, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertEqual(dec_nd.triggered_rule_id, "R7_RACE_TAPER")
        self.assertTrue(any("Distancia de carrera objetivo no especificada" in l for l in dec_nd.limitations))


class TestCoachCoherenceHistory68(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_coherence.db"
        database._DB_INITIALIZED = False
        database.init_db()
        database.set_setting("locked_weekly_plan", json.dumps(_current_week_plan()))

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def test_coherence_detects_unjustified_flip_and_repeated_recommendations(self):
        plan = _current_week_plan()
        ctx = _base_ctx()
        ctx["eficiencia_aerobica"] = {"status": "ok", "comparable": True, "ef_change_pct": 4.0}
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
            r1 = adaptive_service.run_adaptive_coach_cycle(
                athlete_id="aaron",
                context_v1=ctx,
                weekly_plan=plan,
                use_gemini=False,
                invalidate_stale=False,
            )
            self.assertEqual(r1["allowed_action"], "INCREASE_VOLUME_MODERATE")

            # Force an opposite proposal with the exact same source_data_hash to test coherence detector
            ctx_red = copy.deepcopy(ctx)
            ctx_red["carga_y_recuperacion"].update({"ctl": 40.0, "atl": 56.0, "tsb": -16.0})
            ctx_red["sueno_y_bienestar"]["sleep_hours"] = 5.0
            dec_red = adaptive_rules.evaluate_adaptive_rules(ctx_red)
            import adaptive_plan
            p_red = adaptive_plan.build_adaptive_proposal(
                plan,
                dec_red,
                ctx_red,
            )
            p_red["source_data_hash"] = r1["source_data_hash"]
            adaptive_history.save_adaptive_proposal(p_red)

        coh = adaptive_service.evaluate_coach_coherence(athlete_id="aaron", limit=10)
        self.assertEqual(coh["status"], "warning")
        codes = [a["code"] for a in coh["alerts"]]
        self.assertIn("unjustified_flip", codes)
        self.assertTrue(coh["latest_vs_previous"]["changed"])

    def test_acwr_zero_division_and_extreme_values_safe(self):
        # CTL = 0.0 -> no ZeroDivisionError, no ACWR evidence invented
        ctx0 = _base_ctx()
        ctx0["carga_y_recuperacion"].update({"ctl": 0.0, "atl": 25.0, "tsb": -25.0})
        dec0 = adaptive_rules.evaluate_adaptive_rules(ctx0, consecutive_build_weeks=0, days_since_last_activity=1)
        self.assertFalse(any("ACWR" in e for e in dec0.evidences))

        # Extreme ATL = 250, CTL = 15 -> ACWR=16.67 bounded to -15% R3 cut
        ctx_ext = _base_ctx()
        ctx_ext["carga_y_recuperacion"].update({"ctl": 15.0, "atl": 250.0, "tsb": -235.0})
        dec_ext = adaptive_rules.evaluate_adaptive_rules(ctx_ext, consecutive_build_weeks=0, days_since_last_activity=1)
        self.assertEqual(dec_ext.triggered_rule_id, "R3_FATIGUE_CAUTION")
        self.assertEqual(dec_ext.recommended_volume_delta_pct, -15.0)
        self.assertGreaterEqual(dec_ext.bounds.min_volume_delta_pct, -25.0)

    def test_all_remaining_hierarchy_conflicts_and_coherence_edge_cases(self):
        # 1. Illness + fatigue -> R1 wins
        ctx_ill = _base_ctx()
        ctx_ill["carga_y_recuperacion"].update({"ctl": 40.0, "atl": 60.0, "tsb": -20.0})
        dec_ill = adaptive_rules.evaluate_adaptive_rules(ctx_ill, athlete_report={"illness": True})
        self.assertEqual(dec_ill.triggered_rule_id, "R1_PAIN_OR_ILLNESS")
        self.assertTrue(dec_ill.abstained)

        # 2. Fatigue + positive EF progression -> R3 wins over R5
        ctx_fp = _base_ctx()
        ctx_fp["carga_y_recuperacion"].update({"ctl": 40.0, "atl": 55.0, "tsb": -15.0})
        ctx_fp["eficiencia_aerobica"] = {"status": "ok", "comparable": True, "ef_change_pct": 5.0}
        dec_fp = adaptive_rules.evaluate_adaptive_rules(ctx_fp, consecutive_build_weeks=1, days_since_last_activity=1)
        self.assertEqual(dec_fp.triggered_rule_id, "R3_FATIGUE_CAUTION")

        # 3. Insufficient data + taper/deload -> R0_DATA_GATE wins
        ctx_nodata = _base_ctx()
        ctx_nodata["carga_y_recuperacion"].update({"disponible": False, "ctl": None, "atl": None, "tsb": None, "sample_quality": "insufficient"})
        ctx_nodata["perfil_y_objetivos"] = {
            "carrera_objetivo": {"nombre": "10K", "fecha": (date.today() + timedelta(days=3)).isoformat(), "distancia_km": 10.0, "activo": True}
        }
        dec_nd = adaptive_rules.evaluate_adaptive_rules(ctx_nodata, consecutive_build_weeks=4)
        self.assertEqual(dec_nd.triggered_rule_id, "R0_DATA_GATE")
        self.assertTrue(dec_nd.abstained)

        # 4. Post-race recovery + positive EF progression -> R7 post-race wins over R5
        ctx_pr = _base_ctx()
        ref_pr = date.fromisoformat(ctx_pr["reference_date"])
        ctx_pr["eficiencia_aerobica"] = {"status": "ok", "comparable": True, "ef_change_pct": 4.5}
        ctx_pr["perfil_y_objetivos"] = {
            "carrera_objetivo": {"nombre": "21K", "fecha": (ref_pr - timedelta(days=2)).isoformat(), "distancia_km": 21.1, "activo": True}
        }
        dec_pr = adaptive_rules.evaluate_adaptive_rules(ctx_pr, consecutive_build_weeks=1, days_since_last_activity=2)
        self.assertEqual(dec_pr.triggered_rule_id, "R7_RACE_TAPER")
        self.assertEqual(dec_pr.recommended_volume_delta_pct, -25.0)
        self.assertFalse(dec_pr.bounds.allow_high_intensity)

        # 5. Coherence with empty/insufficient history returns ok
        coh_empty = adaptive_service.evaluate_coach_coherence(athlete_id="unknown_athlete_68", limit=10)
        self.assertEqual(coh_empty["status"], "ok")
        self.assertEqual(coh_empty["proposals_analyzed"], 0)


if __name__ == "__main__":
    unittest.main()
