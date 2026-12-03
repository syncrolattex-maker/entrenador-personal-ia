import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import main


class TestAdaptiveCoachUI(unittest.TestCase):
    def test_01_html_contains_adaptive_coach_panel(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="adaptive-coach-card"',
            'id="adaptive-coach-status-pill"',
            'id="adaptive-coach-evaluate-btn"',
            'id="adaptive-coach-refresh-btn"',
            'id="adaptive-coach-error"',
            'id="adaptive-coach-feedback"',
            'id="adaptive-coach-body"',
        ):
            self.assertIn(marker, html)

    def test_02_adaptive_coach_ui_states_and_actions_in_node(self):
        root = Path(__file__).resolve().parents[1]
        app_js_path = root / "static" / "app.js"

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf-8");

// Slice helper functions needed by Adaptive Coach (_escHtml, _formatCoachSourceMeta, Adaptive Coach block)
const escStart = src.indexOf("function _escHtml(");
const escEnd = src.indexOf("\nfunction ", escStart + 10);
const fmtStart = src.indexOf("function _formatCoachSourceMeta(");
const fmtEnd = src.indexOf("\nfunction ", fmtStart + 10);
const adStart = src.indexOf("var _adaptiveCoachState = {");
assert(escStart !== -1 && fmtStart !== -1 && adStart !== -1, "Could not locate Adaptive Coach slices");

const code = [
  src.slice(escStart, escEnd),
  src.slice(fmtStart, fmtEnd),
  src.slice(adStart),
].join("\n\n");

const elements = {};
function makeEl(id) {
  const el = {
    id,
    innerHTML: "",
    textContent: "",
    value: "",
    checked: false,
    disabled: false,
    className: "",
    style: { display: "none" },
  };
  elements[id] = el;
  return el;
}

[
  "adaptive-coach-body",
  "adaptive-coach-status-pill",
  "adaptive-coach-error",
  "adaptive-coach-feedback",
  "adaptive-coach-refresh-btn",
  "adaptive-coach-evaluate-btn",
  "adaptive-reject-box",
  "adaptive-reject-reason",
  "adaptive-apply-confirm-check",
].forEach(makeEl);

let mockMode = "empty"; // empty | abstention | proposed | accepted | stale_apply | fallback_insufficient
let apiCalls = [];
let weeklyPlanReloads = 0;
let dashboardReloads = 0;

function makeProposal(overrides = {}) {
  return Object.assign({
    proposal_id: "11111111-1111-4111-8111-111111111111",
    week_start: "2026-12-01",
    status: "proposed",
    applicable: true,
    triggered_rule_id: "R2_HIGH_FATIGUE_DELOAD",
    allowed_action: "REDUCE_VOLUME",
    volume_delta_pct: -12.0,
    confidence_level: "media",
    rules_version: "adaptive_rules_v1",
    evidences: ["TSB -22.5 indica fatiga acumulada"],
    limitations: ["Sin datos de sueño de ayer"],
    diffs: [{
      fecha: "2026-12-04",
      dia: "Viernes",
      change_type: "volume_reduction",
      before: { titulo: "Rodaje 10 km", duracion_min: 55, distancia_km: 10, zona_objetivo: "Z2" },
      after: { titulo: "Rodaje Suave 8.8 km", duracion_min: 48, distancia_km: 8.8, zona_objetivo: "Z2" },
      reason: "Reducción controlada por fatiga",
    }],
    created_at: "2026-12-03T10:00:00Z",
    updated_at: "2026-12-03T10:00:00Z",
  }, overrides);
}

const sandbox = {
  _coachLastContext: null,
  document: {
    getElementById: (id) => elements[id] || null,
  },
  loadWeeklyPlan: () => { weeklyPlanReloads += 1; },
  loadDashboardSummary: () => { dashboardReloads += 1; },
  aaronfitAuthFetch: async (url, opts = {}) => {
    apiCalls.push({ url, method: (opts.method || "GET").toUpperCase(), body: opts.body ? JSON.parse(opts.body) : null });

    if (url.startsWith("/api/coach/adaptive/active")) {
      if (mockMode === "empty") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", week_start: "2026-12-01", active_recommendation: null, history: [] }) };
      }
      if (mockMode === "abstention") {
        return {
          ok: true, status: 200,
          json: async () => ({
            status: "ok", week_start: "2026-12-01",
            active_recommendation: makeProposal({
              status: "proposed", applicable: false, allowed_action: "ABSTAIN",
              triggered_rule_id: "R0_INSUFFICIENT_DATA", volume_delta_pct: 0, diffs: [],
              evidences: [], limitations: ["Histórico insuficiente (< 3 sesiones)"],
            }),
            history: [],
          }),
        };
      }
      if (mockMode === "proposed") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", week_start: "2026-12-01", active_recommendation: makeProposal({ status: "proposed" }), history: [] }) };
      }
      if (mockMode === "accepted") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", week_start: "2026-12-01", active_recommendation: makeProposal({ status: "accepted" }), history: [] }) };
      }
      if (mockMode === "applied") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", week_start: "2026-12-01", active_recommendation: null, history: [makeProposal({ status: "applied" })] }) };
      }
      if (mockMode === "stale_apply") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", week_start: "2026-12-01", active_recommendation: null, history: [makeProposal({ status: "invalid" })] }) };
      }
    }

    if (url === "/api/coach/context") {
      if (mockMode === "abstention") {
        return {
          ok: true, status: 200,
          json: async () => ({ status: "ok", context: { carga_y_recuperacion: { disponible: false, sample_quality: "insufficient" }, eficiencia_aerobica: { status: "insufficient" }, sueno_y_bienestar: null } }),
        };
      }
      return {
        ok: true, status: 200,
        json: async () => ({ status: "ok", context: { carga_y_recuperacion: { disponible: true, sample_quality: "ok", ctl: 42, atl: 55, tsb: -13 }, eficiencia_aerobica: { status: "ok", comparable: true, ef_change_pct: 1.5 }, sueno_y_bienestar: { sleep_hours: 7.2, resting_hr: 51, hrv_ms: 48 } } }),
      };
    }

    if (url === "/api/coach/briefing") {
      return { ok: true, status: 200, json: async () => ({ status: "ok", coach: { interpretacion: "Carga exigente esta semana." } }) };
    }

    if (url === "/api/coach/adaptive/evaluate") {
      mockMode = "proposed";
      return {
        ok: true, status: 200,
        json: async () => ({
          status: "ok",
          service_status: "degraded_fallback",
          source_mode: "deterministic_fallback_on_error",
          recommendation: Object.assign(makeProposal({ status: "proposed" }), {
            explanation: {
              proposal_id: "11111111-1111-4111-8111-111111111111",
              summary: "Explicación determinista de respaldo ante fallo temporal de Gemini.",
              decision_explanation: "Activada regla R2_HIGH_FATIGUE_DELOAD.",
              evidence_interpretation: "TSB -22.5 respalda descarga.",
              expected_benefits: ["Podría facilitar la recuperación."],
              potential_tradeoffs: ["Menor estímulo aeróbico semanal."],
              limitations: ["Sin datos de sueño de ayer"],
              source_mode: "deterministic_fallback_on_error",
            },
          }),
        }),
      };
    }

    if (url.endsWith("/accept")) {
      mockMode = "accepted";
      return { ok: true, status: 200, json: async () => ({ status: "ok", proposal: makeProposal({ status: "accepted" }) }) };
    }

    if (url.endsWith("/reject")) {
      mockMode = "empty";
      return { ok: true, status: 200, json: async () => ({ status: "ok", proposal: makeProposal({ status: "rejected" }) }) };
    }

    if (url.endsWith("/apply")) {
      if (mockMode === "stale_apply") {
        return { ok: false, status: 409, json: async () => ({ detail: "Conflicto de vigencia: el plan o contexto han cambiado." }) };
      }
      mockMode = "applied";
      return { ok: true, status: 200, json: async () => ({ status: "ok", applied: true, changes_applied: 1, proposal: makeProposal({ status: "applied" }) }) };
    }

    return { ok: false, status: 404, json: async () => ({}) };
  },
};

vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {
  // 1. Empty state (no active recommendation)
  mockMode = "empty";
  await sandbox.loadAdaptiveCoachPanel(false);
  assert(elements["adaptive-coach-body"].innerHTML.includes("No hay ninguna propuesta adaptativa activa"));
  assert(!elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-accept"));
  assert(!elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-apply"));

  // 2. Abstention + insufficient data -> no accept/apply actions
  mockMode = "abstention";
  await sandbox.loadAdaptiveCoachPanel(true);
  assert(elements["adaptive-coach-body"].innerHTML.includes("Datos insuficientes"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("No aplicable al calendario"));
  assert(!elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-accept"));
  assert(!elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-apply"));

  // 3. Evaluate -> shows deterministic fallback explanation + proposed diff + accept/reject (NOT apply yet)
  await sandbox.evaluateAdaptiveCoach(true);
  assert(elements["adaptive-coach-body"].innerHTML.includes("Explicación determinista de respaldo"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("Rodaje 10 km"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("Rodaje Suave 8.8 km"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-accept"));
  assert(!elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-apply"));

  // 4. Reject requires reason
  elements["adaptive-reject-reason"].value = "   ";
  await sandbox.rejectAdaptiveProposal("11111111-1111-4111-8111-111111111111");
  assert(elements["adaptive-coach-error"].style.display === "block");

  // 5. Accept -> shows apply confirmation, does NOT reload weekly plan yet
  await sandbox.acceptAdaptiveProposal("11111111-1111-4111-8111-111111111111");
  assert.strictEqual(weeklyPlanReloads, 0);
  assert(elements["adaptive-coach-body"].innerHTML.includes("adaptive-btn-apply"));

  // 6. Apply blocked without explicit confirmation checkbox
  elements["adaptive-apply-confirm-check"].checked = false;
  await sandbox.applyAdaptiveProposal("11111111-1111-4111-8111-111111111111");
  assert(elements["adaptive-coach-error"].style.display === "block");
  assert.strictEqual(weeklyPlanReloads, 0);

  // 7. Stale apply (409) displays conflict message and refreshes state
  mockMode = "stale_apply";
  elements["adaptive-apply-confirm-check"].checked = true;
  await sandbox.applyAdaptiveProposal("11111111-1111-4111-8111-111111111111");
  assert(elements["adaptive-coach-error"].textContent.includes("Conflicto de vigencia"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("Obsoleta"));

  // 8. Valid apply with confirmation succeeds and refreshes weekly plan
  mockMode = "accepted";
  await sandbox.loadAdaptiveCoachPanel(true);
  elements["adaptive-apply-confirm-check"].checked = true;
  await sandbox.applyAdaptiveProposal("11111111-1111-4111-8111-111111111111");
  assert.strictEqual(weeklyPlanReloads, 1);
  assert.strictEqual(dashboardReloads, 1);
  assert(elements["adaptive-coach-feedback"].textContent.includes("1 cambios aplicados"));
  assert(elements["adaptive-coach-body"].innerHTML.includes("Aplicada"));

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


class TestAdaptiveCoachEndToEndSQLite(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "adaptive_ui_e2e.db")
        self._orig_get_conn = database._get_conn
        database._get_conn = lambda: sqlite3.connect(self._db_path)
        database._DB_INITIALIZED = False
        database.init_db()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_GARMIN_READONLY": "1",
                "AARONFIT_SESSION_SECRET": "adaptive-ui-e2e-secret",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "adaptive-ui-e2e-pass",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        database._get_conn = self._orig_get_conn
        database._DB_INITIALIZED = False
        self._tmp.cleanup()

    def test_03_anonymous_blocked_and_accept_does_not_mutate_calendar_while_garmin_readonly(self):
        anon = TestClient(main.app)
        self.assertEqual(anon.get("/api/coach/adaptive/active").status_code, 401)

        client = TestClient(main.app)
        lr = client.post("/api/auth/login", json={"username": "aaron", "password": "adaptive-ui-e2e-pass"})
        self.assertEqual(lr.status_code, 200)
        csrf = lr.json()["csrf_token"]
        hdrs = {"X-CSRF-Token": csrf}

        # Seed locked weekly plan for current week
        from datetime import date, timedelta
        today = date.today()
        w_start = (today - timedelta(days=today.weekday())).isoformat()
        plan = {
            "semana_inicio": w_start,
            "dias": [
                {"fecha": w_start, "dia": "Lunes", "tipo": "Carrera", "titulo": "Rodaje 10 km", "duracion_min": 55, "distancia_km": 10.0, "zona_objetivo": "Z2", "completado": False}
            ],
        }
        database.set_setting("locked_weekly_plan", json.dumps(plan))

        # Active starts empty
        r_active = client.get("/api/coach/adaptive/active?include_history=true")
        self.assertEqual(r_active.status_code, 200)
        self.assertIsNone(r_active.json()["active_recommendation"])

        # Garmin status remains readonly
        r_garmin = client.get("/api/garmin/status")
        self.assertEqual(r_garmin.status_code, 200)
        self.assertTrue(r_garmin.json()["readonly"])
