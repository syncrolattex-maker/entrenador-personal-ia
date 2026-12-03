"""
tests/test_coach_memory_v1.py — Tests for AaronFit 2.0 Phase 4 (Persistent Coach Memory):
1. Persistence across connections & restarts
2. SQLite & PostgreSQL compatibility
3. User isolation (athlete_id)
4. Idempotent updates without duplicates
5. Versioning & memory_hash inside source_data_hash
6. Cache invalidation when memory changes
7. Context when no memory is available
8. Expired / contradictory data handling
9. Separation between confirmed facts, AaronFit calculations, prior recommendations, and hypotheses
10. Absence of raw full conversations or sensitive keys
11. Section 7: fallback never labels ATL > CTL & TSB < 0 as "equilibrada"
"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import ai_coach
import analytics_engine as ae
import auth
import database
import garmin_client
import main
from tests.test_gemini_coach_v1 import _make_daily_summaries, _make_sample_activities


class TestCoachMemoryV1(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_pg_url = database.DATABASE_URL
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "coach_memory_test.db"
        database._DB_INITIALIZED = False
        database.init_db()
        ai_coach.invalidate_ai_cache()
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"

    def tearDown(self):
        main.app.dependency_overrides.pop(auth.require_authenticated_athlete, None)
        ai_coach.invalidate_ai_cache()
        database.LOCAL_DB_PATH = self._orig_db_path
        database._DB_INITIALIZED = self._orig_db_init
        database.DATABASE_URL = self._orig_pg_url
        self._tmp.cleanup()

    def test_1_persistence_across_restarts_and_idempotent_upsert(self):
        m1 = database.upsert_coach_memory(
            "aaron",
            confirmed_profile={"disponibilidad_semanal": ["mar", "jue", "sab", "dom"], "fuerza_max_dias": 2},
            active_goals=[{"nombre": "10K Valencia", "fecha": "2027-01-10"}],
            aaronfit_history_summary={"tendencia_6s": "+25%"},
            pending_hypotheses=[{"texto": "Posible mejora de cadencia en subidas", "confirmada": False}],
        )
        self.assertEqual(m1["memory_version"], 1)

        # Simulate server restart: reset _DB_INITIALIZED and re-read
        database._DB_INITIALIZED = False
        m_reloaded = database.get_coach_memory("aaron")
        self.assertIsNotNone(m_reloaded)
        self.assertEqual(m_reloaded["memory_version"], 1)
        self.assertEqual(m_reloaded["confirmed_profile"]["fuerza_max_dias"], 2)

        # Idempotent update increments version and does NOT duplicate rows
        m2 = database.upsert_coach_memory(
            "aaron",
            confirmed_profile={"disponibilidad_semanal": ["lun", "mie", "vie", "dom"], "fuerza_max_dias": 2},
        )
        self.assertEqual(m2["memory_version"], 2)
        self.assertNotEqual(m1["memory_hash"], m2["memory_hash"])

        conn = sqlite3.connect(str(database.LOCAL_DB_PATH))
        cnt = conn.execute("SELECT COUNT(*) FROM coach_memory WHERE athlete_id = 'aaron'").fetchone()[0]
        conn.close()
        self.assertEqual(cnt, 1)

    def test_2_user_isolation_and_no_memory_context(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)

        # Context with no memory available -> memoria_deportiva is None
        self.assertIsNone(database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat()))
        ctx_empty = ae.build_gemini_coach_context_v1(acts, summaries, coach_memory=None, ref_date=ref)
        self.assertIsNone(ctx_empty["memoria_deportiva"])

        # Write memory for user B only; user A must NOT see user B's memory
        database.upsert_coach_memory("other_athlete", confirmed_profile={"nota": "secreto_usuario_b"})
        database.record_coach_interaction(
            "other_athlete",
            interaction_type="briefing",
            recommendation={"titulo": "Secreto B", "disciplina": "Ciclismo"},
            source_mode="deterministic_no_key",
            source_data_hash="hash_b",
            valid_until="2026-12-03",
        )
        self.assertIsNone(database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat()))
        snap_b = database.build_coach_memory_snapshot("other_athlete", ref_date=ref.isoformat())
        self.assertEqual(snap_b["athlete_id"], "other_athlete")
        self.assertEqual(snap_b["datos_confirmados_usuario"]["preferencias_y_disponibilidad"]["nota"], "secreto_usuario_b")

    def test_3_expired_goals_prior_recs_separation_and_sensitive_strip(self):
        ref = date(2026, 12, 3)
        database.upsert_coach_memory(
            "aaron",
            confirmed_profile={
                "disponibilidad": "4 días",
                "email": "aaron@secret.local",
                "password": "123",
            },
            active_goals=[
                {"nombre": "Carrera Caducada", "fecha": "2026-10-01"},
                {"nombre": "10K Futuro", "fecha": "2027-02-01"},
            ],
            aaronfit_history_summary={"ctl_anterior": 20.0},
            pending_hypotheses=[{"hipotesis": "Posible sobrecarga gemelo"}],
        )
        # Past interaction from 2 days ago (expired valid_until)
        database.record_coach_interaction(
            "aaron",
            interaction_type="ask",
            question_summary="¿Qué hago hoy?",
            recommendation={"titulo": "Series 6x1000", "disciplina": "Carrera", "polyline": "secret_poly"},
            source_mode="gemini_live",
            source_data_hash="old_hash",
            valid_until="2026-12-01",
        )

        snap = database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat())
        self.assertEqual(snap["datos_confirmados_usuario"]["objetivos_caducados_excluidos"], 1)
        self.assertEqual(len(snap["datos_confirmados_usuario"]["objetivos_vigentes"]), 1)
        self.assertEqual(snap["datos_confirmados_usuario"]["objetivos_vigentes"][0]["nombre"], "10K Futuro")

        # Sensitive keys stripped
        raw_snap = json.dumps(snap)
        self.assertNotIn("aaron@secret.local", raw_snap)
        self.assertNotIn("secret_poly", raw_snap)

        # Prior recommendation separated and marked NOT vigente
        recs = snap["recomendaciones_previas_coach"]
        self.assertEqual(len(recs), 1)
        self.assertFalse(recs[0]["vigente"])
        self.assertEqual(recs[0]["origen"], "recomendacion_gemini_previa")
        self.assertEqual(len(snap["hipotesis_pendientes"]), 1)

    def test_4_memory_hash_in_source_data_hash_invalidates_cache(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)

        database.upsert_coach_memory("aaron", confirmed_profile={"dias": 3})
        mem1 = database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat())
        ctx1 = ae.build_gemini_coach_context_v1(acts, summaries, coach_memory=mem1, ref_date=ref)

        fake_resp = MagicMock()
        fake_resp.text = json.dumps({
            "observaciones": ["Obs 1"],
            "evidencias": ["Ev 1"],
            "interpretacion": "Interp 1",
            "recomendacion_siguiente_entrenamiento": {
                "titulo": "Rodaje Z2",
                "disciplina": "Carrera",
                "duracion_min": 40,
                "intensidad_objetivo": "Esfuerzo suave",
                "justificacion": "CTL=25.1",
            },
            "confianza": {"nivel": "media", "motivo": "Sin HRV"},
            "limitaciones": ["HRV null"],
        })
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = fake_resp

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch.object(ai_coach, "HAS_GENAI", True), \
             patch.object(ai_coach, "genai", MagicMock(Client=MagicMock(return_value=mock_client))):
            ai_coach.generate_gemini_coach_v1(ctx1, use_cache=True)
            self.assertEqual(mock_client.models.generate_content.call_count, 1)

            # Update memory -> memory_hash & source_data_hash change -> cache invalidated
            database.upsert_coach_memory("aaron", confirmed_profile={"dias": 5})
            mem2 = database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat())
            ctx2 = ae.build_gemini_coach_context_v1(acts, summaries, coach_memory=mem2, ref_date=ref)
            self.assertNotEqual(ctx1["source_data_hash"], ctx2["source_data_hash"])

            ai_coach.generate_gemini_coach_v1(ctx2, use_cache=True)
            self.assertEqual(mock_client.models.generate_content.call_count, 2)

    def test_5_section7_fallback_never_calls_atl_gt_ctl_balanced_and_postgres_sql_compat(self):
        ref = date(2026, 12, 3)
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)  # produces CTL=25.1, ATL=35.0, TSB=-9.9 (ATL > CTL, TSB < 0)
        ctx = ae.build_gemini_coach_context_v1(acts, summaries, ref_date=ref)
        self.assertGreater(ctx["carga_y_recuperacion"]["atl"], ctx["carga_y_recuperacion"]["ctl"])
        self.assertLess(ctx["carga_y_recuperacion"]["tsb"], 0)

        resp = ai_coach._deterministic_coach_v1(ctx, mode="deterministic_preview")
        just = resp["recomendacion_siguiente_entrenamiento"]["justificacion"].lower()
        self.assertNotIn("equilibrada", just)
        self.assertIn("carga aguda superior a la crónica", just)

        # PostgreSQL SQL syntax (%s + SERIAL + ON CONFLICT) verification via mocked PG conn
        executed_sql = []

        class FakePgCur:
            description = [("athlete_id",), ("memory_version",), ("memory_hash",), ("confirmed_profile_json",), ("active_goals_json",), ("aaronfit_history_summary_json",), ("pending_hypotheses_json",), ("updated_at",)]

            def execute(self, sql, params=None):
                executed_sql.append(sql)

            def fetchone(self):
                return None

            def fetchall(self):
                return []

        class FakePgConn:
            def cursor(self):
                return FakePgCur()

            def commit(self):
                pass

            def close(self):
                pass

        with patch.object(database, "_get_conn", return_value=FakePgConn()), \
             patch.object(database, "_ph", return_value="%s"), \
             patch.object(database, "_DB_INITIALIZED", True):
            database.upsert_coach_memory("aaron", confirmed_profile={"dias": 4})
            self.assertTrue(any("%s" in s and "ON CONFLICT (athlete_id) DO UPDATE" in s for s in executed_sql))

        # FastAPI /api/coach/briefing records compact interaction
        client = TestClient(main.app)
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
             patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(database, "get_activities_for_analytics", return_value=acts), \
             patch.object(database, "get_daily_summaries", return_value=summaries), \
             patch.object(database, "get_cached_hr_zones", return_value=[]):
            res = client.get("/api/coach/briefing")
            self.assertEqual(res.status_code, 200)
            ints = database.get_recent_coach_interactions("aaron", limit=5)
            self.assertEqual(len(ints), 1)
            self.assertEqual(ints[0]["interaction_type"], "briefing")

    def test_6_cache_hit_no_duplicate_interaction_no_self_invalidation_and_question_separation(self):
        ref = date.today()
        acts = _make_sample_activities(ref)
        summaries = _make_daily_summaries(ref)
        client = TestClient(main.app)

        call_idx = {"n": 0}

        def fake_generate(**kwargs):
            call_idx["n"] += 1
            r = MagicMock()
            r.text = json.dumps({
                "observaciones": [f"Obs {call_idx['n']}"],
                "evidencias": ["Ev 1"],
                "interpretacion": f"Resp {call_idx['n']}",
                "recomendacion_siguiente_entrenamiento": {
                    "titulo": "Rodaje suave",
                    "disciplina": "Carrera",
                    "duracion_min": 40,
                    "intensidad_objetivo": "Esfuerzo suave",
                    "justificacion": "Volumen estable",
                },
                "confianza": {"nivel": "media", "motivo": "Sin HRV"},
                "limitaciones": ["HRV null"],
            })
            return r

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = fake_generate

        with patch.dict(os.environ, {"GEMINI_API_KEY": "cache-key"}), \
             patch.object(ai_coach, "HAS_GENAI", True), \
             patch.object(ai_coach, "genai", MagicMock(Client=MagicMock(return_value=mock_client))), \
             patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(database, "get_activities_for_analytics", return_value=acts), \
             patch.object(database, "get_daily_summaries", return_value=summaries), \
             patch.object(database, "get_cached_hr_zones", return_value=[]):
            # 1. Two consecutive briefing calls -> 1st live, 2nd cache hit, 0 duplicate interaction
            b1 = client.get("/api/coach/briefing").json()
            b2 = client.get("/api/coach/briefing").json()
            self.assertFalse(b1["coach"]["cache_hit"])
            self.assertTrue(b2["coach"]["cache_hit"])
            self.assertEqual(b1["context_summary"]["source_data_hash"], b2["context_summary"]["source_data_hash"])
            self.assertEqual(mock_client.models.generate_content.call_count, 1)
            self.assertEqual(len(database.get_recent_coach_interactions("aaron", limit=10)), 1)

            # 2. Two different questions -> separate cache entries, not reused across questions
            q1 = client.post("/api/coach/ask", json={"question": "¿Cómo va mi ritmo?"}).json()
            q2 = client.post("/api/coach/ask", json={"question": "¿Debo hacer fuerza hoy?"}).json()
            self.assertEqual(mock_client.models.generate_content.call_count, 3)
            self.assertNotEqual(q1["coach"]["interpretacion"], q2["coach"]["interpretacion"])
            q1_again = client.post("/api/coach/ask", json={"question": "¿Cómo va mi ritmo?"}).json()
            self.assertTrue(q1_again["coach"]["cache_hit"])
            self.assertEqual(mock_client.models.generate_content.call_count, 3)

        # 3. Real sports data change invalidates cache
        acts_changed = acts + [{
            "external_id": "run_new_extra",
            "start_date": f"{ref.isoformat()} 08:00:00",
            "sport_type": "Carrera",
            "distance_km": 12.0,
            "duration_min": 60.0,
            "avg_hr": 144,
        }]
        with patch.dict(os.environ, {"GEMINI_API_KEY": "cache-key"}), \
             patch.object(ai_coach, "HAS_GENAI", True), \
             patch.object(ai_coach, "genai", MagicMock(Client=MagicMock(return_value=mock_client))), \
             patch.object(garmin_client, "is_garmin_connected", return_value=True), \
             patch.object(database, "get_activities_for_analytics", return_value=acts_changed), \
             patch.object(database, "get_daily_summaries", return_value=summaries), \
             patch.object(database, "get_cached_hr_zones", return_value=[]):
            b3 = client.get("/api/coach/briefing").json()
            self.assertFalse(b3["coach"]["cache_hit"])
            self.assertNotEqual(b3["context_summary"]["source_data_hash"], b1["context_summary"]["source_data_hash"])
            self.assertEqual(mock_client.models.generate_content.call_count, 4)

    def test_7_reject_arbitrary_athlete_id_on_all_coach_endpoints(self):
        client = TestClient(main.app)
        with patch.object(garmin_client, "is_garmin_connected", return_value=True):
            self.assertEqual(client.get("/api/coach/context?athlete_id=other").status_code, 403)
            self.assertEqual(client.get("/api/coach/briefing?athlete_id=other").status_code, 403)
            self.assertEqual(client.post("/api/coach/ask", json={"question": "Hola", "athlete_id": "other"}).status_code, 403)
            self.assertEqual(client.get("/api/coach/memory?athlete_id=other").status_code, 403)
            self.assertEqual(client.post("/api/coach/memory", json={"athlete_id": "other", "confirmed_profile": {"x": 1}}).status_code, 403)

    def test_8_provenance_mapping_for_every_source_mode_and_inline_secret_scrubbing(self):
        ref = date(2026, 12, 3)
        database.upsert_coach_memory(
            "aaron",
            confirmed_profile={"nota": "Mi clave GCDC_SUPERSECRET y AIzaSyFakeKey123456 y mail aaron@example.com"},
        )
        for idx, (sm, expected_origin) in enumerate([
            ("gemini_live", "recomendacion_gemini_previa"),
            ("deterministic_no_key", "recomendacion_determinista_previa"),
            ("deterministic_fallback", "recomendacion_determinista_previa"),
            ("deterministic_preview", "preview_determinista"),
        ]):
            database.record_coach_interaction(
                "aaron",
                interaction_type="ask",
                question_summary=f"Q{idx}",
                recommendation={"titulo": f"Rec {sm}", "disciplina": "Carrera"},
                source_mode=sm,
                source_data_hash=f"h_{idx}",
                valid_until=ref.isoformat(),
            )

        snap = database.build_coach_memory_snapshot("aaron", ref_date=ref.isoformat(), interactions_limit=10)
        nota = snap["datos_confirmados_usuario"]["preferencias_y_disponibilidad"]["nota"]
        self.assertNotIn("GCDC_SUPERSECRET", nota)
        self.assertNotIn("AIzaSyFakeKey123456", nota)
        self.assertNotIn("aaron@example.com", nota)
        self.assertIn("[REDACTED]", nota)

        by_mode = {r["source_mode"]: r["origen"] for r in snap["recomendaciones_previas_coach"]}
        self.assertEqual(by_mode["gemini_live"], "recomendacion_gemini_previa")
        self.assertEqual(by_mode["deterministic_no_key"], "recomendacion_determinista_previa")
        self.assertEqual(by_mode["deterministic_fallback"], "recomendacion_determinista_previa")
        self.assertEqual(by_mode["deterministic_preview"], "preview_determinista")

    def test_9_concurrent_updates_atomic_versioning_and_goal_validation(self):
        # 1. Concurrent partial updates must not lose data and must increment memory_version atomically
        errors = []

        def worker_profile():
            try:
                database.upsert_coach_memory("aaron", confirmed_profile={"disponibilidad": "4d"})
            except Exception as e:
                errors.append(e)

        def worker_hypotheses():
            try:
                database.upsert_coach_memory("aaron", pending_hypotheses=[{"texto": "Hipótesis A"}])
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker_profile)
        t2 = threading.Thread(target=worker_hypotheses)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(errors, [])

        mem = database.get_coach_memory("aaron")
        self.assertIsNotNone(mem)
        self.assertEqual(mem["memory_version"], 2)
        self.assertEqual(mem["confirmed_profile"].get("disponibilidad"), "4d")
        self.assertEqual(len(mem["pending_hypotheses"]), 1)

        # 2. Invalid dates, contradictions, and recommendations posing as confirmed goals rejected
        client = TestClient(main.app)
        self.assertEqual(
            client.post("/api/coach/memory", json={"active_goals": [{"nombre": "10K", "fecha": "2026-99-99"}]}).status_code,
            400,
        )
        self.assertEqual(
            client.post("/api/coach/memory", json={"active_goals": [
                {"nombre": "10K A", "fecha": "2027-03-01"},
                {"nombre": "Media B", "fecha": "2027-03-01"},
            ]}).status_code,
            400,
        )
        self.assertEqual(
            client.post("/api/coach/memory", json={"active_goals": [
                {"nombre": "10K Sugerido", "fecha": "2027-04-01", "origen": "recomendacion_gemini_previa"},
            ]}).status_code,
            400,
        )
        database.set_setting("carrera_objetivo", json.dumps({"nombre": "10K Valencia", "fecha": "2027-05-01"}))
        self.assertEqual(
            client.post("/api/coach/memory", json={"active_goals": [
                {"nombre": "Maratón Madrid", "fecha": "2027-05-01"},
            ]}).status_code,
            400,
        )

    def test_10_init_db_migrates_existing_garmin_v3_db_and_handles_failure_atomically(self):
        # Build a legacy DB that has schema_version_garmin_sync_v3='1' + historical data, WITHOUT coach tables
        legacy_path = Path(self._tmp.name) / "legacy_garmin_v3.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('schema_version_garmin_sync_v3', '1')")
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('carrera_objetivo', '{\"nombre\":\"10K\"}')")
        conn.commit()
        conn.close()

        database.LOCAL_DB_PATH = legacy_path
        database._DB_INITIALIZED = False

        # 1. If migration fails, schema_version_coach_v1 must NOT be marked as complete
        with patch.object(database, "_ensure_coach_tables", side_effect=RuntimeError("simulated migration failure")):
            with self.assertRaises(RuntimeError):
                database.init_db()
        self.assertFalse(database._DB_INITIALIZED)
        conn_chk = sqlite3.connect(str(legacy_path))
        row_ver = conn_chk.execute("SELECT value FROM app_settings WHERE key='schema_version_coach_v1'").fetchone()
        conn_chk.close()
        self.assertIsNone(row_ver)

        # 2. Normal init_db() migrates coach tables + index while preserving historical data
        database.init_db()
        self.assertTrue(database._DB_INITIALIZED)
        conn_ok = sqlite3.connect(str(legacy_path))
        tables = {r[0] for r in conn_ok.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        indexes = {r[0] for r in conn_ok.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        coach_ver = conn_ok.execute("SELECT value FROM app_settings WHERE key='schema_version_coach_v1'").fetchone()
        hist_goal = conn_ok.execute("SELECT value FROM app_settings WHERE key='carrera_objetivo'").fetchone()
        conn_ok.close()
        self.assertIn("coach_memory", tables)
        self.assertIn("coach_interactions", tables)
        self.assertIn("idx_coach_interactions_athlete_created", indexes)
        self.assertEqual(coach_ver[0], "1")
        self.assertEqual(hist_goal[0], '{"nombre":"10K"}')

        # 3. Second init_db() is idempotent without errors or duplicates
        database._DB_INITIALIZED = False
        database.init_db()
        self.assertTrue(database._DB_INITIALIZED)


if __name__ == "__main__":
    unittest.main()
