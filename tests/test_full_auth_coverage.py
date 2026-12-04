import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import main


class TestFullAuthCoverageBackend(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "full_auth_test.db")
        self._orig_get_conn = database._get_conn
        database._get_conn = lambda: sqlite3.connect(self._db_path)
        database._DB_INITIALIZED = False
        database.init_db()
        self._env_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_GARMIN_READONLY": "1",
                "AARONFIT_SESSION_SECRET": "full-auth-coverage-secret-663a1",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "full-auth-pass-663a1",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        database._get_conn = self._orig_get_conn
        database._DB_INITIALIZED = False
        self._tmp.cleanup()

    def _login_client(self):
        client = TestClient(main.app)
        res = client.post(
            "/api/auth/login",
            json={"username": "aaron", "password": "full-auth-pass-663a1"},
        )
        self.assertEqual(res.status_code, 200)
        csrf = res.json()["csrf_token"]
        return client, csrf

    def test_01_public_spa_routes_and_login_work_without_session(self):
        client = TestClient(main.app)
        for path in ("/", "/inicio", "/plan", "/historial", "/analisis", "/perfil"):
            res = client.get(path)
            self.assertEqual(res.status_code, 200, f"Public SPA route {path} failed")

    def test_02_anonymous_access_rejected_across_all_private_endpoints(self):
        client = TestClient(main.app)
        private_routes = [
            ("GET", "/estado-db"),
            ("POST", "/webhook-iphone"),
            ("POST", "/registrar-actividad"),
            ("GET", "/api/ejercicios-catalogo"),
            ("GET", "/api/rapidapi-exercises/chest"),
            ("GET", "/api/musclewiki/ejercicios"),
            ("GET", "/api/yoga-poses"),
            ("GET", "/historial-actividades"),
            ("GET", "/ejercicio-detalle/bodyparts"),
            ("GET", "/recomendacion-hoy"),
            ("POST", "/generar-entrenamiento"),
            ("POST", "/sincronizar-carrera"),
            ("GET", "/rutina-hoy"),
            ("POST", "/api/garmin/set-key"),
            ("GET", "/api/garmin/status"),
            ("POST", "/api/garmin/login"),
            ("POST", "/api/garmin/import-tokens"),
            ("POST", "/api/garmin/mfa"),
            ("GET", "/api/garmin/sync"),
            ("GET", "/api/data/health"),
            ("POST", "/api/garmin/send-workout"),
            ("POST", "/api/garmin/export-fit"),
            ("POST", "/api/training/cancel-day"),
            ("GET", "/api/carrera-objetivo"),
            ("POST", "/api/carrera-objetivo"),
            ("GET", "/api/plan-semanal"),
            ("POST", "/api/training/sync-garmin-calendar"),
            ("POST", "/api/training/goals"),
            ("GET", "/api/activities"),
            ("GET", "/api/activities/fake-id"),
            ("GET", "/api/activity/fake-id/analysis"),
            ("GET", "/api/settings/threshold-pace"),
            ("POST", "/api/settings/threshold-pace"),
            ("PATCH", "/api/activities/fake-id"),
            ("GET", "/api/activities/fake-id/gpx"),
            ("GET", "/api/analytics/summit"),
            ("GET", "/api/analytics/overview"),
            ("GET", "/api/analytics/efficiency"),
            ("GET", "/api/analytics/ai-interpretation"),
            ("GET", "/api/analytics/compare?start_a=2026-01-01&end_a=2026-01-07&start_b=2026-01-08&end_b=2026-01-14"),
            ("GET", "/api/gear"),
            ("POST", "/api/gear"),
            ("POST", "/api/activities/fake-id/rpe"),
            ("POST", "/api/personal-records/official"),
            ("GET", "/api/segments"),
            ("POST", "/api/segments"),
            ("GET", "/api/wellness/today"),
            ("GET", "/api/wellness/history"),
            ("GET", "/api/wellness/readiness"),
            ("POST", "/api/wellness/sync"),
            ("GET", "/api/wellness/checkin"),
            ("POST", "/api/wellness/checkin"),
            ("GET", "/api/dashboard/summary"),
        ]
        for method, path in private_routes:
            res = client.request(method, path)
            self.assertEqual(res.status_code, 401, f"{method} {path} should return 401 anonymously, got {res.status_code}")

    def test_03_authenticated_owner_read_and_write_with_sqlite(self):
        client, csrf = self._login_client()
        headers = {"X-CSRF-Token": csrf}

        # Read dashboard & data health
        r_dash = client.get("/api/dashboard/summary")
        self.assertEqual(r_dash.status_code, 200)
        r_health = client.get("/api/data/health")
        self.assertEqual(r_health.status_code, 200)

        # Write & read gear in real SQLite
        r_gear_post = client.post(
            "/api/gear",
            json={"name": "Pegasus 41", "gear_type": "running", "brand": "Nike", "initial_km": 10.0, "alert_km": 700.0},
            headers=headers,
        )
        self.assertEqual(r_gear_post.status_code, 200)
        r_gear_get = client.get("/api/gear")
        self.assertEqual(r_gear_get.status_code, 200)
        names = [g.get("name") for g in r_gear_get.json().get("gear", [])]
        self.assertIn("Pegasus 41", names)

        # Write & read threshold pace in real SQLite
        r_tp_post = client.post("/api/settings/threshold-pace", json={"threshold_pace_sec": 290}, headers=headers)
        self.assertEqual(r_tp_post.status_code, 200)
        r_tp_get = client.get("/api/settings/threshold-pace")
        self.assertEqual(r_tp_get.status_code, 200)
        self.assertEqual(r_tp_get.json()["threshold_pace_sec"], 290)

        # Garmin readonly stays blocked even when authenticated
        r_garmin = client.post("/api/garmin/send-workout", json={"tipo_sesion": "Carrera"}, headers=headers)
        self.assertEqual(r_garmin.status_code, 200)
        self.assertEqual(r_garmin.json()["status"], "readonly_blocked")

    def test_04_csrf_and_athlete_impersonation_rejected_with_403(self):
        client, csrf = self._login_client()

        # Missing CSRF on write
        r_no_csrf = client.post(
            "/api/gear",
            json={"name": "Test Shoe", "gear_type": "running"},
        )
        self.assertEqual(r_no_csrf.status_code, 403)

        # Wrong CSRF on write
        r_bad_csrf = client.post(
            "/api/wellness/checkin",
            json={"date": "2026-12-03", "energy": 4},
            headers={"X-CSRF-Token": "wrong-csrf-token"},
        )
        self.assertEqual(r_bad_csrf.status_code, 403)

        # Impersonation via query param
        r_imp_query = client.get("/api/dashboard/summary?athlete_id=otro")
        self.assertEqual(r_imp_query.status_code, 403)

        # Impersonation via JSON body
        r_imp_body = client.post(
            "/api/gear",
            json={"athlete_id": "otro", "name": "Hack Shoe", "gear_type": "running"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_imp_body.status_code, 403)


class TestFullAuthCoverageFrontend(unittest.TestCase):
    def test_05_no_unprotected_private_fetch_calls_and_css_modal_lock(self):
        root = Path(__file__).resolve().parents[1]
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        css = (root / "static" / "theme-stitch.css").read_text(encoding="utf-8")

        # CSS must hide overlays when body.auth-locked is active
        lock_block = css[css.find("body.auth-locked"):css.find("{", css.find("body.auth-locked"))]
        self.assertIn(".guided-overlay", lock_block)
        self.assertIn(".flyover-modal-overlay", lock_block)

        # Every raw fetch( in app.js must only be inside the 4 auth functions or _authFetch fallback
        allowed_raw_lines = {
            'fetch("/api/auth/session"',
            'fetch("/api/auth/login"',
            'fetch("/api/auth/logout"',
            "fetch(url, fetchOpts)",
            "? aaronfitAuthFetch : fetch",
        }
        for idx, line in enumerate(app_js.splitlines(), 1):
            if re.search(r"(?<![A-Za-z0-9_])fetch\(", line) or re.search(r":\s*fetch\b", line):
                self.assertTrue(
                    any(marker in line for marker in allowed_raw_lines),
                    f"Unexpected raw fetch at static/app.js:{idx}: {line.strip()}",
                )

    def test_06_logout_cleanup_and_relogin_without_reload_in_node(self):
        root = Path(__file__).resolve().parents[1]
        app_js_path = root / "static" / "app.js"

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf-8").replace(/\r\n/g, "\n");
const startIdx = src.indexOf("var _aaronfitAuthState = {");
const endIdx = src.indexOf("// ============================================================\n// INIT", startIdx);
assert(startIdx !== -1 && endIdx !== -1, "Could not slice auth block");
const authCode = src.slice(startIdx, endIdx);

const store = new Map([
  ["cached_recommendation", '{"tipo":"Carrera"}'],
  ["cached_recommendation_date", "2026-12-03"],
  ["cached_workout", '{"titulo":"Rodaje"}'],
  ["cached_workout_date", "2026-12-03"],
  ["cached_activity_detail_123", '{"id":123}'],
  ["user_workout_preferences", '{"nivel":"medio"}'],
  ["cached_version", "v100"],
]);

const elements = {};
function makeEl(id, initialDisplay = "none", initialHtml = "") {
  const el = {
    id,
    style: { display: initialDisplay },
    innerHTML: initialHtml,
    textContent: "",
    value: "",
    disabled: false,
  };
  elements[id] = el;
  return el;
}

makeEl("auth-gate-screen", "none");
makeEl("auth-checking-panel", "none");
makeEl("auth-login-card", "none");
makeEl("auth-retry-panel", "none");
makeEl("auth-login-error", "none");
makeEl("auth-retry-message", "none");
makeEl("auth-login-username", "block");
makeEl("auth-login-password", "block");
makeEl("auth-login-submit", "block");
makeEl("btn-auth-logout", "block");
makeEl("profile-logout-error", "none");
makeEl("coach-v1-briefing", "block", "<div>Private briefing</div>");
makeEl("coach-ask-result", "block", "<div>Private answer</div>");
makeEl("activities-feed", "block", "<div>Private feed</div>");
makeEl("history-list", "block", "<div>Private history</div>");
makeEl("dashboard-summary-cards", "block", "<div>Private cards</div>");
makeEl("rec-tipo-label", "block", "Carrera");
makeEl("rec-razon-text", "block", "Private reason");
makeEl("guided-overlay", "flex");
makeEl("flyover-3d-modal", "flex");

const bodyClasses = new Set(["auth-locked"]);
let dashCalls = [];
let initAppCalls = 0;
let feedCalls = 0;
let wellnessEventsCalls = 0;
let popstateListeners = 0;

const sandbox = {
  _coachV1RenderedOnce: true,
  _coachLastContext: { secret: true },
  _summitLoadedOnce: true,
  localStorage: {
    get length() { return store.size; },
    key: (i) => Array.from(store.keys())[i] || null,
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  },
  document: {
    cookie: "aaronfit_csrf=csrf-tok-123",
    body: {
      classList: {
        add: (c) => bodyClasses.add(c),
        remove: (c) => bodyClasses.delete(c),
        contains: (c) => bodyClasses.has(c),
      },
    },
    getElementById: (id) => elements[id] || null,
  },
  window: {
    addEventListener: (ev) => { if (ev === "popstate") popstateListeners += 1; },
  },
  loadDashboardSummary: (force) => dashCalls.push(Boolean(force)),
  initApp: () => { initAppCalls += 1; },
  loadActivitiesFeed: () => { feedCalls += 1; },
  initWellnessCheckinEvents: () => { wellnessEventsCalls += 1; },
  syncRouteFromLocation: () => {},
  fetch: async (url) => {
    if (url === "/api/auth/login") {
      return {
        status: 200,
        ok: true,
        json: async () => ({ status: "ok", athlete_id: "aaron", csrf_token: "csrf-tok-123" }),
      };
    }
    if (url === "/api/auth/logout") {
      return { status: 200, ok: true, json: async () => ({ status: "ok" }) };
    }
    return { status: 401, ok: false, json: async () => ({}) };
  },
};

vm.createContext(sandbox);
vm.runInContext(authCode, sandbox);

(async () => {
  // 1. First login
  elements["auth-login-username"].value = "aaron";
  elements["auth-login-password"].value = "pass";
  await sandbox.submitAaronFitLogin({ preventDefault: () => {} });
  assert.strictEqual(bodyClasses.has("auth-locked"), false);
  assert.deepStrictEqual(dashCalls, [false]);
  assert.strictEqual(initAppCalls, 1);
  assert.strictEqual(feedCalls, 1);
  assert.strictEqual(wellnessEventsCalls, 1);
  assert.strictEqual(popstateListeners, 1);

  // 2. Logout clears private DOM, modals, and private localStorage keys, keeps preferences
  await sandbox.logoutAaronFitSession();
  assert.strictEqual(bodyClasses.has("auth-locked"), true);
  assert.strictEqual(store.has("cached_recommendation"), false);
  assert.strictEqual(store.has("cached_workout"), false);
  assert.strictEqual(store.has("cached_activity_detail_123"), false);
  assert.strictEqual(store.has("user_workout_preferences"), true);
  assert.strictEqual(store.has("cached_version"), true);
  assert.strictEqual(elements["activities-feed"].innerHTML, "");
  assert.strictEqual(elements["coach-v1-briefing"].innerHTML, "");
  assert.strictEqual(elements["guided-overlay"].style.display, "none");
  assert.strictEqual(elements["flyover-3d-modal"].style.display, "none");

  // 3. Re-login without page reload re-fetches data without duplicating listeners
  elements["auth-login-username"].value = "aaron";
  elements["auth-login-password"].value = "pass";
  await sandbox.submitAaronFitLogin({ preventDefault: () => {} });
  assert.strictEqual(bodyClasses.has("auth-locked"), false);
  assert.deepStrictEqual(dashCalls, [false, true]);
  assert.strictEqual(initAppCalls, 2);
  assert.strictEqual(feedCalls, 2);
  assert.strictEqual(wellnessEventsCalls, 1);
  assert.strictEqual(popstateListeners, 1);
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
