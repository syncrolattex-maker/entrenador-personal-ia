import copy
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import adaptive_coach
import adaptive_history
import adaptive_plan
import adaptive_rules
import adaptive_service
import database
import main


def _make_sample_ctx(tsb: float = -16.0):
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


def _make_sample_plan(w_start: str):
    d2 = (date.fromisoformat(w_start) + timedelta(days=1)).isoformat()
    return {
        "semana_inicio": w_start,
        "dias": [
            {
                "fecha": w_start,
                "dia": "Lunes",
                "tipo": "Fuerza",
                "titulo": "Fuerza Express",
                "duracion_min": 30,
                "completado": False,
            },
            {
                "fecha": d2,
                "dia": "Martes",
                "tipo": "Carrera",
                "titulo": "Rodaje 10 km",
                "duracion_min": 55,
                "distancia_km": 10.0,
                "zona_objetivo": "Z2",
                "completado": False,
            },
        ],
    }


def _make_sample_decision():
    return adaptive_rules.AdaptiveDecision(
        rules_version="adaptive_rules_v1",
        reference_date=date.today().isoformat(),
        triggered_rule_id="R2_FATIGUE_DELOAD",
        allowed_action="REDUCE_VOLUME",
        recommended_volume_delta_pct=-12.0,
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


class TestAdaptivePersistenceAndLifecycle(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "adaptive_663b2.db")
        self._orig_get_conn = database._get_conn
        database._get_conn = lambda: sqlite3.connect(self._db_path)
        database._DB_INITIALIZED = False
        database.init_db()
        adaptive_coach.invalidate_explanation_cache()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_GARMIN_READONLY": "1",
                "AARONFIT_SESSION_SECRET": "adaptive-663b2-secret",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "adaptive-663b2-pass",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        database._get_conn = self._orig_get_conn
        database._DB_INITIALIZED = False
        self._tmp.cleanup()

    def _login(self):
        c = TestClient(main.app)
        lr = c.post("/api/auth/login", json={"username": "aaron", "password": "adaptive-663b2-pass"})
        self.assertEqual(lr.status_code, 200)
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        return c

    def test_01_idempotent_migration_adds_columns_to_legacy_v1_table(self):
        legacy_db = os.path.join(self._tmp.name, "legacy_v1.db")
        conn = sqlite3.connect(legacy_db)
        cur = conn.cursor()
        cur.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute("INSERT INTO app_settings (key, value) VALUES ('schema_version_garmin_sync_v3', '1')")
        cur.execute("INSERT INTO app_settings (key, value) VALUES ('schema_version_coach_v1', '1')")
        cur.execute("INSERT INTO app_settings (key, value) VALUES ('schema_version_adaptive_v1', '1')")
        cur.execute("""
            CREATE TABLE adaptive_proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proposal_uuid TEXT NOT NULL UNIQUE,
                idempotency_key TEXT NOT NULL UNIQUE,
                athlete_id TEXT NOT NULL DEFAULT 'aaron',
                week_start TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed',
                applicable INTEGER NOT NULL DEFAULT 1,
                triggered_rule_id TEXT NOT NULL,
                rules_version TEXT NOT NULL,
                source_data_hash TEXT NOT NULL,
                original_plan_hash TEXT NOT NULL,
                original_plan_json TEXT NOT NULL,
                proposed_plan_json TEXT,
                diffs_json TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                evidences_json TEXT NOT NULL,
                limitations_json TEXT NOT NULL,
                confidence_level TEXT NOT NULL,
                volume_delta_pct REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()

        database._get_conn = lambda: sqlite3.connect(legacy_db)
        database._DB_INITIALIZED = False
        database.init_db()
        # Running init_db a second time is idempotent
        database._DB_INITIALIZED = False
        database.init_db()

        chk = sqlite3.connect(legacy_db)
        cols = {str(r[1]) for r in chk.execute("PRAGMA table_info(adaptive_proposals)").fetchall()}
        ver = chk.execute("SELECT value FROM app_settings WHERE key='schema_version_adaptive_v1'").fetchone()[0]
        chk.close()
        self.assertIn("explanation_json", cols)
        self.assertIn("explanation_source_mode", cols)
        self.assertEqual(ver, "2")

    def test_02_explanation_persistence_no_overwrite_no_reinvoke_and_identity_guards(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _make_sample_plan(w_start)
        ctx = _make_sample_ctx()
        decision = _make_sample_decision()
        database.set_setting("locked_weekly_plan", json.dumps(plan))

        gemini_calls = {"n": 0}

        def fake_explain(proposal, **kwargs):
            gemini_calls["n"] += 1
            return {
                "proposal_id": proposal["proposal_uuid"],
                "source_data_hash": proposal["source_data_hash"],
                "rules_version": proposal["rules_version"],
                "summary": "Resumen Gemini persistido.",
                "decision_explanation": "Regla R2_FATIGUE_DELOAD activada.",
                "evidence_interpretation": "TSB -16.0.",
                "changes_explanation": [],
                "expected_benefits": ["Podría facilitar recuperación."],
                "potential_tradeoffs": ["Menor volumen semanal."],
                "limitations": [],
                "confidence": "media",
                "alternatives": [],
                "source_mode": "gemini_live",
            }

        with patch.object(adaptive_service, "_load_context_v1_from_db", return_value=ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=decision), \
             patch.object(adaptive_coach, "explain_adaptive_proposal", side_effect=fake_explain):
            res1 = adaptive_service.run_adaptive_coach_cycle(athlete_id="aaron", use_gemini=True, use_cache=False)
            self.assertEqual(gemini_calls["n"], 1)
            pid = res1["proposal_id"]

            # Clear in-memory cache and re-run cycle -> must reuse DB explanation without calling Gemini again
            adaptive_coach.invalidate_explanation_cache()
            res2 = adaptive_service.run_adaptive_coach_cycle(athlete_id="aaron", use_gemini=True, use_cache=False)
            self.assertEqual(gemini_calls["n"], 1)
            self.assertEqual(res2["explanation"]["summary"], "Resumen Gemini persistido.")

        # Verify no overwrite when saving another explanation for same proposal
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_history.save_proposal_explanation(
                pid,
                athlete_id="aaron",
                explanation={"proposal_id": "00000000-0000-0000-0000-000000000000", "summary": "Mismatch"},
                source_data_hash=res1["source_data_hash"],
                original_plan_hash=res1["original_plan_hash"],
                rules_version=res1["rules_version"],
            )
        with self.assertRaises(adaptive_history.AdaptiveProposalValidationError):
            adaptive_history.save_proposal_explanation(
                pid,
                athlete_id="aaron",
                explanation={"proposal_id": pid, "summary": "Hash mismatch"},
                source_data_hash="wrong-hash",
                original_plan_hash=res1["original_plan_hash"],
                rules_version=res1["rules_version"],
            )

        kept = adaptive_history.save_proposal_explanation(
            pid,
            athlete_id="aaron",
            explanation={"proposal_id": pid, "summary": "Intento sobrescritura", "source_mode": "deterministic_preview"},
            source_data_hash=res1["source_data_hash"],
            original_plan_hash=res1["original_plan_hash"],
            rules_version=res1["rules_version"],
        )
        self.assertEqual(kept["explanation"]["summary"], "Resumen Gemini persistido.")

    def test_03_fallback_persisted_and_exposed_via_active_api(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _make_sample_plan(w_start)
        ctx = _make_sample_ctx()
        decision = _make_sample_decision()
        database.set_setting("locked_weekly_plan", json.dumps(plan))

        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}), \
             patch.object(adaptive_service, "_load_context_v1_from_db", return_value=ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=decision), \
             patch.object(adaptive_coach.genai, "Client", side_effect=RuntimeError("Gemini down")):
            res = adaptive_service.run_adaptive_coach_cycle(athlete_id="aaron", use_gemini=True, use_cache=False)
            self.assertEqual(res["source_mode"], "deterministic_fallback_on_error")

        c = self._login()
        r_active = c.get("/api/coach/adaptive/active?include_history=true")
        self.assertEqual(r_active.status_code, 200)
        act = r_active.json()["active_recommendation"]
        self.assertIsNotNone(act)
        self.assertEqual(act["explanation_source_mode"], "deterministic_fallback_on_error")
        self.assertIsInstance(act["explanation"], dict)

    def test_04_accepted_proposal_remains_visible_and_applicable_without_reaccept_and_obsolete_blocked(self):
        w_start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        plan = _make_sample_plan(w_start)
        ctx = _make_sample_ctx()
        decision = _make_sample_decision()
        database.set_setting("locked_weekly_plan", json.dumps(plan))

        c = self._login()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}), \
             patch.object(adaptive_service, "_load_context_v1_from_db", return_value=ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=decision), \
             patch.object(adaptive_coach.genai, "Client", side_effect=RuntimeError("offline")):
            r_eval = c.post("/api/coach/adaptive/evaluate", json={"use_gemini": True})
            self.assertEqual(r_eval.status_code, 200)
            pid = r_eval.json()["recommendation"]["proposal_id"]

            # 1. Proposed visible
            self.assertEqual(c.get("/api/coach/adaptive/active").json()["active_recommendation"]["status"], "proposed")

            # 2. Accept -> still visible on reload (/active returns status == 'accepted')
            self.assertEqual(c.post(f"/api/coach/adaptive/proposals/{pid}/accept", json={}).status_code, 200)
            act_after_accept = c.get("/api/coach/adaptive/active").json()["active_recommendation"]
            self.assertIsNotNone(act_after_accept)
            self.assertEqual(act_after_accept["proposal_id"], pid)
            self.assertEqual(act_after_accept["status"], "accepted")

            # 3. Apply directly without re-accepting
            r_apply = c.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True})
            self.assertEqual(r_apply.status_code, 200)
            self.assertIsNone(c.get("/api/coach/adaptive/active").json()["active_recommendation"])

            # 4. Terminal state ('applied') stays excluded and Garmin readonly stays True
            self.assertTrue(c.get("/api/garmin/status").json()["readonly"])

        # 5. Stale accepted proposal blocked (409) when context changes
        updated_plan = json.loads(database.get_setting("locked_weekly_plan"))
        prop2 = adaptive_plan.build_adaptive_proposal(updated_plan, decision, context_v1=ctx, athlete_id="aaron")
        adaptive_history.save_adaptive_proposal(prop2)
        pid2 = prop2["proposal_uuid"]
        with patch.object(adaptive_service, "_load_context_v1_from_db", return_value=ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=decision):
            self.assertEqual(c.post(f"/api/coach/adaptive/proposals/{pid2}/accept", json={}).status_code, 200)

        mutated_ctx = _make_sample_ctx(tsb=8.0)
        with patch.object(adaptive_service, "_load_context_v1_from_db", return_value=mutated_ctx), \
             patch.object(adaptive_rules, "evaluate_adaptive_rules", return_value=decision):
            self.assertEqual(c.post(f"/api/coach/adaptive/proposals/{pid2}/apply", json={"confirm": True}).status_code, 409)

    def test_05_frontend_abstention_persistence_spanish_label_and_logout_cleanup(self):
        root = Path(__file__).resolve().parents[1]
        app_js_path = root / "static" / "app.js"

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf-8").replace(/\r\n/g, "\n");
const escStart = src.indexOf("function _escHtml(");
const escEnd = src.indexOf("\nfunction ", escStart + 10);
const fmtStart = src.indexOf("function _formatCoachSourceMeta(");
const fmtEnd = src.indexOf("\nfunction ", fmtStart + 10);
const authStart = src.indexOf("var _aaronfitAuthState = {");
const authEnd = src.indexOf("// ============================================================\n// INIT", authStart);
const adStart = src.indexOf("var _adaptiveCoachState = {");

const code = [
  src.slice(escStart, escEnd),
  src.slice(fmtStart, fmtEnd),
  src.slice(authStart, authEnd),
  src.slice(adStart),
].join("\n\n");

const elements = {};
function makeEl(id) {
  const el = { id, innerHTML: "", textContent: "", value: "", checked: false, disabled: false, className: "", style: { display: "none" } };
  elements[id] = el;
  return el;
}
[
  "auth-gate-screen", "auth-checking-panel", "auth-login-card", "auth-retry-panel",
  "auth-login-error", "auth-retry-message", "btn-auth-logout", "profile-logout-error",
  "adaptive-coach-body", "adaptive-coach-status-pill", "adaptive-coach-error",
  "adaptive-coach-feedback", "adaptive-coach-refresh-btn", "adaptive-coach-evaluate-btn",
].forEach(makeEl);

const bodyClasses = new Set();
const sandbox = {
  _coachLastContext: null,
  _coachV1RenderedOnce: false,
  _summitLoadedOnce: true,
  document: {
    cookie: "aaronfit_csrf=tok1",
    body: { classList: { add: (c) => bodyClasses.add(c), remove: (c) => bodyClasses.delete(c), contains: (c) => bodyClasses.has(c) } },
    getElementById: (id) => elements[id] || null,
  },
  fetch: async (url, opts = {}) => {
    if (url === "/api/auth/logout") {
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    if (url === "/api/coach/adaptive/evaluate") {
      return {
        ok: true, status: 200,
        json: async () => ({
          status: "ok",
          service_status: "abstained",
          source_mode: "gemini_live",
          recommendation: {
            proposal_id: "22222222-2222-4222-8222-222222222222",
            week_start: "2026-12-01",
            status: "proposed",
            applicable: false,
            triggered_rule_id: "R0_DATA_GATE",
            allowed_action: "ABSTAIN_INSUFFICIENT_DATA",
            volume_delta_pct: 0,
            confidence_level: "baja",
            rules_version: "adaptive_rules_v1",
            evidences: ["actividades_6s=3"],
            limitations: ["Sin datos de sueño"],
            diffs: [],
            explanation: {
              proposal_id: "22222222-2222-4222-8222-222222222222",
              summary: "Abstención por falta de datos.",
              decision_explanation: "Regla R0_DATA_GATE activada.",
              evidence_interpretation: "Solo 3 actividades.",
              limitations: ["Sin datos de sueño"],
              source_mode: "gemini_live",
            },
          },
        }),
      };
    }
    if (url.startsWith("/api/coach/adaptive/active")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          status: "ok",
          week_start: "2026-12-01",
          active_recommendation: null,
          history: [{
            proposal_id: "22222222-2222-4222-8222-222222222222",
            week_start: "2026-12-01",
            status: "proposed",
            applicable: false,
            triggered_rule_id: "R0_DATA_GATE",
            allowed_action: "ABSTAIN_INSUFFICIENT_DATA",
            diffs: [],
            updated_at: "2026-12-03T12:00:00Z",
          }],
        }),
      };
    }
    if (url === "/api/coach/context") {
      return { ok: true, status: 200, json: async () => ({ status: "ok", context: { carga_y_recuperacion: { disponible: false, sample_quality: "insufficient" } } }) };
    }
    if (url === "/api/coach/briefing") {
      return { ok: true, status: 200, json: async () => ({ status: "ok", coach: {} }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  },
};

vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {
  await sandbox.evaluateAdaptiveCoach(true);
  const html = elements["adaptive-coach-body"].innerHTML;
  assert(html.includes("R0_DATA_GATE"), "Must preserve R0_DATA_GATE");
  assert(html.includes("actividades_6s=3"), "Must preserve evidences");
  assert(html.includes("Abstención por falta de datos."), "Must preserve Gemini explanation");
  assert(html.includes("Abstenerse por datos insuficientes"), "Must use Spanish label");
  assert(!html.includes("adaptive-btn-accept"), "Abstention must not show accept button");
  assert(!html.includes("adaptive-btn-apply"), "Abstention must not show apply button");

  await sandbox.logoutAaronFitSession();
  assert.strictEqual(sandbox._adaptiveCoachState.lastEvaluatedRecommendation, null);
  assert.strictEqual(elements["adaptive-coach-body"].innerHTML, "");
  console.log("OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(app_js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertEqual(proc.stdout.strip(), "OK")
