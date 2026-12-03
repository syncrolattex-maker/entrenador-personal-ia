"""
tests/test_gemini_coach_v1.py — Tests for AaronFit 2.0 Phases 2 & 3:
- 6-week vs previous 6-week comparison (weeks_6)
- Exact parity with AaronFit Engine (CTL/ATL/TSB, EF)
- Strict null handling vs real 0 (no fake 0s for missing HRV/wellness/WKO5)
- JSON schema validation (GeminiCoachV1Response) & deterministic fallback
- Full source_data_hash cache & invalidation
- Sanitization of sensitive/geographical fields
- SQLite & PostgreSQL compatibility
"""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import ai_coach
import analytics_engine as ae
import database
import garmin_client
import main


def _make_sample_activities(ref: date):
    acts = []
    # 4 runs in recent 6 weeks (days 2..35 ago)
    for idx, d_ago in enumerate([3, 10, 20, 32]):
        d_str = (ref - timedelta(days=d_ago)).isoformat()
        acts.append({
            "external_id": f"run_rec_{idx}",
            "start_date": f"{d_str} 07:30:00",
            "sport_type": "Carrera",
            "distance_km": 10.0,
            "duration_min": 50.0,  # 5:00/km
            "avg_hr": 145 + idx,
            "max_hr": 168,
            "elevation_gain": 60.0,
            "elevation_loss": 58.0,
            "relative_effort": 70.0,
            "polyline": "encoded_secret_polyline",
            "email": "private@example.com",
        })
    # 4 runs in previous 6 weeks (days 45..78 ago), slightly slower & higher HR
    for idx, d_ago in enumerate([45, 55, 65, 76]):
        d_str = (ref - timedelta(days=d_ago)).isoformat()
        acts.append({
            "external_id": f"run_prev_{idx}",
            "start_date": f"{d_str} 07:30:00",
            "sport_type": "Carrera",
            "distance_km": 8.0,
            "duration_min": 44.0,  # 5:30/km
            "avg_hr": 152,
            "max_hr": 172,
            "elevation_gain": 40.0,
            "elevation_loss": 40.0,
            "relative_effort": 58.0,
        })
    return acts


def _make_daily_summaries(ref: date, days: int = 60):
    rows = []
    for i in range(days):
        d = (ref - timedelta(days=i)).isoformat()
        is_active = (i % 2 == 0)
        rows.append({
            "date": d,
            "relative_effort": 65.0 if is_active else 0.0,
            "total_km": 10.0 if is_active else 0.0,
            "total_min": 50.0 if is_active else 0.0,
            "activities_count": 1 if is_active else 0,
            "day_status": "active" if is_active else "rest",
            "ctl": 0.0,
            "atl": 0.0,
            "tsb": 0.0,
        })
    return rows


class TestGeminiCoachV1(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_pg_url = database.DATABASE_URL
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "coach_v1_test.db"
        database._DB_INITIALIZED = False
        database.init_db()
        ai_coach.invalidate_ai_cache()

    def tearDown(self):
        ai_coach.invalidate_ai_cache()
        database.LOCAL_DB_PATH = self._orig_db_path
        database._DB_INITIALIZED = self._orig_db_init
        database.DATABASE_URL = self._orig_pg_url
        self._tmp.cleanup()

    def test_1_weeks_6_comparison_and_engine_parity(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)

        comps = ae.build_standard_comparisons(acts, ref_date=ref)
        self.assertIn("weeks_6", comps)
        w6 = comps["weeks_6"]
        self.assertEqual(w6["sample_quality"], "reliable")
        self.assertEqual(w6["current"]["activities_count"], 4)
        self.assertEqual(w6["current"]["distance_km"], 40.0)
        self.assertEqual(w6["previous"]["activities_count"], 4)
        self.assertEqual(w6["previous"]["distance_km"], 32.0)
        self.assertEqual(w6["deltas"]["distance_km_diff"], 8.0)
        self.assertEqual(w6["deltas"]["distance_pct"], 25.0)
        self.assertLess(w6["deltas"]["run_pace_sec_diff"], 0)  # faster pace

        ewma = ae.compute_training_load_ewma(summaries, ref_date=ref, output_days=90)
        ctx = ae.build_gemini_coach_context_v1(
            acts,
            summaries,
            race_goal={"nombre": "10K Valencia", "fecha": "2027-01-10", "distancia_km": 10},
            ref_date=ref,
        )
        self.assertEqual(ctx["schema_version"], "gemini_coach_context_v1")
        self.assertNotIn("metric_catalog", ctx)
        self.assertEqual(ctx["carga_y_recuperacion"]["ctl"], ewma["latest"]["ctl"])
        self.assertEqual(ctx["carga_y_recuperacion"]["atl"], ewma["latest"]["atl"])
        self.assertEqual(ctx["carga_y_recuperacion"]["tsb"], ewma["latest"]["tsb"])
        self.assertEqual(ctx["perfil_y_objetivos"]["carrera_objetivo"]["nombre"], "10K Valencia")

    def test_2_null_handling_never_zero_for_missing_data_and_legacy_wko5(self):
        ref = date(2026, 12, 3)
        # Empty activities + wellness missing HRV
        wellness_no_hrv = {
            "wellness": {
                "date": ref.isoformat(),
                "day_status": "partial",
                "sleep_hours": 7.2,
                "sleep_score": None,
                "resting_hr": 52,
                "hrv_ms": None,
                "body_battery_max": None,
                "body_battery_min": None,
                "steps": 6500,
            },
            "checkin": None,
            "baselines": None,
            "readiness": {"estado": "ok", "score": 72, "motivos": []},
        }
        ctx = ae.build_gemini_coach_context_v1([], [], wellness_payload=wellness_no_hrv, ref_date=ref)
        self.assertEqual(ctx["ultimas_6_semanas"]["activities_count"], 0)
        self.assertIsNone(ctx["ultimas_6_semanas"]["distance_km"])
        self.assertIsNone(ctx["carga_y_recuperacion"]["ctl"])
        self.assertIsNone(ctx["sueno_y_bienestar"]["hrv_ms"])
        self.assertFalse(ctx["metadatos_metricas"]["sueno_y_bienestar"]["hrv_disponible"])

        # Completely absent wellness -> sueno_y_bienestar is None
        ctx_no_well = ae.build_gemini_coach_context_v1([], [], wellness_payload=None, ref_date=ref)
        self.assertIsNone(ctx_no_well["sueno_y_bienestar"])

        # Legacy get_wko5_metrics without INTERVALS_API_KEY must NOT return fake 0.0
        with patch.dict(os.environ, {"INTERVALS_API_KEY": ""}):
            res_empty = asyncio.run(main.get_wko5_metrics())
            self.assertIsNone(res_empty["ctl_fitness"])
            self.assertIsNone(res_empty["atl_fatiga"])
            self.assertIsNone(res_empty["tsb_forma"])
            self.assertEqual(res_empty["source"], "unavailable")

    def test_3_sanitization_json_schema_and_deterministic_fallback(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)
        ctx = ae.build_gemini_coach_context_v1(acts, summaries, ref_date=ref)

        sanitized = ai_coach.sanitize_snapshot_for_gemini({"ctx": ctx, "raw": acts[0]})
        raw_str = json.dumps(sanitized)
        self.assertNotIn("encoded_secret_polyline", raw_str)
        self.assertNotIn("private@example.com", raw_str)

        # Fallback without GEMINI_API_KEY
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            resp = ai_coach.generate_gemini_coach_v1(ctx, question="¿Cómo va mi carga?", use_cache=False)
            self.assertEqual(resp["source_mode"], "deterministic_no_key")
            validated = ai_coach.GeminiCoachV1Response(**resp)
            self.assertTrue(len(validated.evidencias) >= 1)
            self.assertTrue(len(validated.limitaciones) >= 1)
            self.assertIn("40.0", " ".join(validated.evidencias) + " " + validated.interpretacion)

    def test_4_live_gemini_mock_cache_hit_and_invalidation(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)
        ctx = ae.build_gemini_coach_context_v1(acts, summaries, ref_date=ref)

        fake_payload = {
            "observaciones": ["Acumulas 40.0 km en 4 sesiones en las últimas 6 semanas."],
            "evidencias": ["Delta 6s: +8.0 km (+25.0%), CTL=29.5."],
            "interpretacion": "Progresión controlada respecto a las 6 semanas anteriores.",
            "recomendacion_siguiente_entrenamiento": {
                "titulo": "Rodaje aeróbico Z2",
                "disciplina": "Carrera",
                "duracion_min": 45,
                "intensidad_objetivo": "Z2 (5:00-5:15 /km)",
                "justificacion": "Respaldado por CTL y volumen estable de 40.0 km.",
            },
            "confianza": {"nivel": "media", "motivo": "Sin datos de HRV ni bienestar."},
            "limitaciones": ["HRV y sueño ausentes (null)."],
        }
        fake_resp = MagicMock()
        fake_resp.text = json.dumps(fake_payload)
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = fake_resp

        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key-for-test"}), \
             patch.object(ai_coach, "HAS_GENAI", True), \
             patch.object(ai_coach, "genai", MagicMock(Client=MagicMock(return_value=mock_client))):
            r1 = ai_coach.generate_gemini_coach_v1(ctx, use_cache=True)
            r2 = ai_coach.generate_gemini_coach_v1(ctx, use_cache=True)
            self.assertEqual(r1["source_mode"], "gemini_live")
            self.assertEqual(r2["source_mode"], "gemini_live")
            self.assertEqual(mock_client.models.generate_content.call_count, 1)

            # Change race_goal -> source_data_hash changes -> cache invalidates automatically
            ctx2 = ae.build_gemini_coach_context_v1(
                acts,
                summaries,
                race_goal={"nombre": "Media Maratón", "fecha": "2027-03-01", "distancia_km": 21.1},
                ref_date=ref,
            )
            self.assertNotEqual(ctx["source_data_hash"], ctx2["source_data_hash"])
            r3 = ai_coach.generate_gemini_coach_v1(ctx2, use_cache=True)
            self.assertEqual(r3["source_mode"], "gemini_live")
            self.assertEqual(mock_client.models.generate_content.call_count, 2)

    def test_5_fastapi_coach_endpoints_and_postgres_cache_compat(self):
        ref = date.today()
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)
        client = TestClient(main.app)

        import auth
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        try:
            with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
                 patch.object(garmin_client, "is_garmin_connected", return_value=True), \
                 patch.object(database, "get_activities_for_analytics", return_value=acts), \
                 patch.object(database, "get_daily_summaries", return_value=summaries), \
                 patch.object(database, "get_cached_hr_zones", return_value=[]):
                r_ctx = client.get("/api/coach/context")
                self.assertEqual(r_ctx.status_code, 200)
                self.assertEqual(r_ctx.json()["context"]["schema_version"], "gemini_coach_context_v1")

                r_brief = client.get("/api/coach/briefing")
                self.assertEqual(r_brief.status_code, 200)
                coach = r_brief.json()["coach"]
                ai_coach.GeminiCoachV1Response(**coach)

                r_ask = client.post("/api/coach/ask", json={"question": "¿Debo subir volumen esta semana?"})
                self.assertEqual(r_ask.status_code, 200)
                ai_coach.GeminiCoachV1Response(**r_ask.json()["coach"])

                r_empty = client.post("/api/coach/ask", json={"question": "   "})
                self.assertEqual(r_empty.status_code, 400)
        finally:
            main.app.dependency_overrides.pop(auth.require_authenticated_athlete, None)

        # Mocked PostgreSQL cache persistence check (%s path)
        pg_store = {}

        def fake_get_setting(k):
            return pg_store.get(k)

        def fake_set_setting(k, v):
            pg_store[k] = v

        with patch.object(database, "get_setting", side_effect=fake_get_setting), \
             patch.object(database, "set_setting", side_effect=fake_set_setting):
            ctx = ae.build_gemini_coach_context_v1(acts, summaries, ref_date=ref)
            fake_resp = MagicMock()
            fake_resp.text = json.dumps({
                "observaciones": ["Obs PG"],
                "evidencias": ["Ev PG"],
                "interpretacion": "Interp PG",
                "recomendacion_siguiente_entrenamiento": {
                    "titulo": "Rodaje Z2",
                    "disciplina": "Carrera",
                    "duracion_min": 40,
                    "intensidad_objetivo": "Z2",
                    "justificacion": "Just PG",
                },
                "confianza": {"nivel": "media", "motivo": "Mock PG"},
                "limitaciones": ["HRV null"],
            })
            mock_client = MagicMock()
            mock_client.models.generate_content.return_value = fake_resp
            with patch.dict(os.environ, {"GEMINI_API_KEY": "pg-key"}), \
                 patch.object(ai_coach, "HAS_GENAI", True), \
                 patch.object(ai_coach, "genai", MagicMock(Client=MagicMock(return_value=mock_client))):
                ai_coach._COACH_V1_CACHE.clear()
                ai_coach.generate_gemini_coach_v1(ctx, use_cache=True)
                self.assertTrue(any(k.startswith("gemini_coach_v1_cache:") for k in pg_store))
                # Clear in-memory cache and verify DB cache hit avoids second Gemini call
                ai_coach._COACH_V1_CACHE.clear()
                r_pg_hit = ai_coach.generate_gemini_coach_v1(ctx, use_cache=True)
                self.assertEqual(r_pg_hit["interpretacion"], "Interp PG")
                self.assertEqual(mock_client.models.generate_content.call_count, 1)

    def test_6_unavailable_load_is_null_not_zero_and_prevents_balanced_load_claim(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        # Only 2 active days in 42d -> sample_quality == 'insufficient'
        sparse_summaries = [
            {
                "date": (ref - timedelta(days=2)).isoformat(),
                "relative_effort": 40.0,
                "total_km": 6.0,
                "total_min": 35.0,
                "activities_count": 1,
            },
            {
                "date": (ref - timedelta(days=10)).isoformat(),
                "relative_effort": 45.0,
                "total_km": 7.0,
                "total_min": 40.0,
                "activities_count": 1,
            },
        ]
        ctx = ae.build_gemini_coach_context_v1(acts, sparse_summaries, ref_date=ref)
        load = ctx["carga_y_recuperacion"]
        self.assertEqual(load["sample_quality"], "insufficient")
        self.assertFalse(load["disponible"])
        self.assertIsNone(load["ctl"])
        self.assertIsNone(load["atl"])
        self.assertIsNone(load["tsb"])
        self.assertIsNone(load["day_tss"])

        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            resp = ai_coach.generate_gemini_coach_v1(ctx, use_cache=False)
            self.assertEqual(resp["source_mode"], "deterministic_no_key")
            self.assertEqual(resp["confianza"]["nivel"], "baja")
            self.assertNotIn("equilibrada", resp["recomendacion_siguiente_entrenamiento"]["justificacion"].lower())
            self.assertNotIn("5:00", resp["recomendacion_siguiente_entrenamiento"]["intensidad_objetivo"])
            self.assertTrue(any("no disponibles" in lim.lower() for lim in resp["limitaciones"]))

    def test_7_active_days_reflection_efficiency_comparability_and_no_invented_zones(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)
        ctx = ae.build_gemini_coach_context_v1(acts, summaries, threshold_pace_sec=None, ref_date=ref)

        # Real active days in 42d reflected accurately (21 days with i%2==0 in 0..41)
        self.assertEqual(ctx["carga_y_recuperacion"]["recent_42d_active_days"], 21)
        self.assertTrue(ctx["carga_y_recuperacion"]["disponible"])
        self.assertGreater(ctx["carga_y_recuperacion"]["ctl"], 0.0)
        self.assertNotIn("meta", ctx["eficiencia_aerobica"])

        # Without validated threshold, coach must NOT invent 5:00 min/km Z2 pace target
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            resp = ai_coach.generate_gemini_coach_v1(ctx, use_cache=False)
            self.assertEqual(resp["source_mode"], "deterministic_no_key")
            self.assertNotIn("5:00", resp["recomendacion_siguiente_entrenamiento"]["intensidad_objetivo"])
            self.assertIn("esfuerzo", resp["recomendacion_siguiente_entrenamiento"]["intensidad_objetivo"].lower())
            self.assertTrue(any("umbral" in lim.lower() for lim in resp["limitaciones"]))

        # Non-comparable HR difference (> 10 bpm) must be treated as inconclusive
        acts_incomp = _make_sample_activities(ref)
        for a in acts_incomp:
            if a["external_id"].startswith("run_prev_"):
                a["avg_hr"] = 175  # > 10 bpm diff vs ~146.5
        ctx_incomp = ae.build_gemini_coach_context_v1(acts_incomp, summaries, ref_date=ref)
        self.assertFalse(ctx_incomp["eficiencia_aerobica"]["comparable"])
        resp_incomp = ai_coach._deterministic_coach_v1(ctx_incomp, mode="deterministic_preview")
        self.assertEqual(resp_incomp["source_mode"], "deterministic_preview")
        self.assertTrue(any("inconclusa" in lim.lower() for lim in resp_incomp["limitaciones"]))


if __name__ == "__main__":
    unittest.main()
