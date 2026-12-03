"""
Unit tests for Subfase 6.6.3A: Frontend Login, Session Management, CSRF & Logout
(static/index.html, static/theme-stitch.css, static/app.js).
"""
import subprocess
import unittest
from pathlib import Path


class TestAuthUI(unittest.TestCase):
    def test_01_html_and_css_contain_auth_gate_login_logout_and_no_secrets(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        stitch_css = (root / "static" / "theme-stitch.css").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('<body class="auth-locked">', html)
        for dom_id in (
            'id="auth-gate-screen"',
            'id="auth-checking-panel"',
            'id="auth-login-card"',
            'id="auth-login-form"',
            'id="auth-login-username"',
            'id="auth-login-password"',
            'id="auth-login-submit"',
            'id="auth-login-error"',
            'id="auth-retry-panel"',
            'id="auth-retry-btn"',
            'id="btn-auth-logout"',
            'id="topbar-logout-btn"',
        ):
            self.assertIn(dom_id, html)

        for cls in (
            "body.auth-locked",
            ".auth-gate-screen",
            ".auth-login-card",
            ".auth-submit-btn",
            ".auth-error-banner",
            ".auth-logout-btn",
        ):
            self.assertIn(cls, stitch_css)

        # No default credentials or secrets in frontend JS
        self.assertNotIn("AARONFIT_SESSION_SECRET", app_js)
        self.assertNotIn("AaronFit!2026", app_js)

    def test_02_js_login_session_csrf_logout_401_and_no_storage_in_node(self):
        app_js_path = Path(__file__).resolve().parents[1] / "static" / "app.js"
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");

function makeEl(id) {
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    disabled: false,
    style: { display: "" },
    classList: {
      _set: new Set(["auth-locked"]),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); }
    }
  };
}

const elements = {};
for (const id of [
  "auth-gate-screen", "auth-checking-panel", "auth-login-card",
  "auth-retry-panel", "auth-login-error", "auth-retry-message",
  "auth-login-username", "auth-login-password", "auth-login-submit",
  "btn-auth-logout", "profile-logout-error", "coach-v1-briefing", "coach-ask-result"
]) {
  elements[id] = makeEl(id);
}

let storageWrites = 0;
const storageSpy = {
  setItem() { storageWrites++; },
  getItem() { return null; },
  removeItem() {}
};

let fetchLog = [];
let fetchHandler = async () => ({ status: 401, ok: false, json: async () => ({}) });
let bootstrapCalls = 0;

const ctx = {
  console,
  document: {
    cookie: "",
    body: makeEl("body"),
    getElementById(id) { return elements[id] || null; },
    addEventListener() {}
  },
  window: { addEventListener() {} },
  localStorage: storageSpy,
  sessionStorage: storageSpy,
  _coachV1RenderedOnce: false,
  _coachLastContext: null,
  fetch: async (url, opts) => {
    fetchLog.push({ url, opts: opts || {} });
    return fetchHandler(url, opts || {});
  },
  loadDashboardSummary() { bootstrapCalls++; },
  initApp() {},
  loadActivitiesFeed() {},
  initWellnessCheckinEvents() {},
  syncRouteFromLocation() {},
};

// Extract auth section from static/app.js up to INIT
const startIdx = src.indexOf("// AUTH & SESSION MANAGEMENT");
const endIdx = src.indexOf("document.addEventListener(\"DOMContentLoaded\"", startIdx);
assert.ok(startIdx >= 0 && endIdx > startIdx, "Auth block not found in app.js");
const authCode = src.slice(startIdx, endIdx);
vm.runInNewContext(authCode, ctx);

(async () => {
  // 1. Valid session on load -> unlocks app & bootstraps once
  fetchHandler = async (url) => {
    assert.strictEqual(url, "/api/auth/session");
    return { status: 200, ok: true, json: async () => ({ authenticated: true, csrf_token: "csrf_init_1" }) };
  };
  await ctx.checkAaronFitSession();
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), false);
  assert.strictEqual(bootstrapCalls, 1);
  assert.strictEqual(ctx.getAaronFitCsrfToken(), "csrf_init_1");

  // 2. Temporary 503 server error -> shows retry panel (NOT login form)
  ctx._aaronfitAuthState.authenticated = false;
  fetchHandler = async () => ({ status: 503, ok: false, json: async () => ({}) });
  await ctx.checkAaronFitSession();
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), true);
  assert.strictEqual(elements["auth-retry-panel"].style.display, "block");
  assert.strictEqual(elements["auth-login-card"].style.display, "none");

  // 3. Expired / 401 session -> shows login card
  fetchHandler = async () => ({ status: 401, ok: false, json: async () => ({}) });
  await ctx.checkAaronFitSession();
  assert.strictEqual(elements["auth-login-card"].style.display, "block");

  // 4. Failed login (401) -> stays locked with clear error
  elements["auth-login-username"].value = "aaron";
  elements["auth-login-password"].value = "badpass";
  fetchHandler = async () => ({ status: 401, ok: false, json: async () => ({ detail: "Credenciales incorrectas." }) });
  await ctx.submitAaronFitLogin({ preventDefault() {} });
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), true);
  assert.ok(elements["auth-login-error"].textContent.includes("incorrectos"));

  // 5. Successful login (200) -> clears password, stores CSRF in memory only, zero localStorage/sessionStorage
  elements["auth-login-username"].value = "aaron";
  elements["auth-login-password"].value = "goodpass";
  fetchLog = [];
  fetchHandler = async (url, opts) => {
    assert.strictEqual(url, "/api/auth/login");
    assert.strictEqual(opts.credentials, "include");
    return { status: 200, ok: true, json: async () => ({ status: "ok", athlete_id: "aaron", csrf_token: "csrf_live_2" }) };
  };
  await ctx.submitAaronFitLogin({ preventDefault() {} });
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), false);
  assert.strictEqual(elements["auth-login-password"].value, "");
  assert.strictEqual(storageWrites, 0);

  // 6. aaronfitAuthFetch sends credentials: include + X-CSRF-Token on POST, handles 401 without loop
  fetchLog = [];
  fetchHandler = async (url, opts) => {
    if (url === "/api/coach/ask") return { status: 401, ok: false, json: async () => ({ detail: "Sesión revocada" }) };
    if (url === "/api/auth/session") return { status: 401, ok: false, json: async () => ({}) };
    return { status: 200, ok: true, json: async () => ({}) };
  };
  await ctx.aaronfitAuthFetch("/api/coach/ask", { method: "POST", body: "{}" });
  assert.strictEqual(fetchLog[0].opts.credentials, "include");
  assert.strictEqual(fetchLog[0].opts.headers["X-CSRF-Token"], "csrf_live_2");
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), true);
  // Repeated handleUnauthorizedSession while already locked -> no loop
  ctx.handleUnauthorizedSession("again");
  assert.strictEqual(ctx._aaronfitAuthState.authenticated, false);

  // 7. Failed logout (500) -> does NOT pretend logout succeeded
  ctx._aaronfitAuthState.authenticated = true;
  ctx._aaronfitAuthState.csrfToken = "csrf_live_3";
  ctx.document.body.classList.remove("auth-locked");
  fetchHandler = async () => ({ status: 500, ok: false });
  await ctx.logoutAaronFitSession();
  assert.strictEqual(ctx._aaronfitAuthState.authenticated, true);
  assert.strictEqual(elements["profile-logout-error"].style.display, "block");

  // 8. Successful logout (200) -> sends X-CSRF-Token + credentials: include, locks app
  fetchLog = [];
  fetchHandler = async () => ({ status: 200, ok: true, json: async () => ({ status: "ok" }) });
  await ctx.logoutAaronFitSession();
  assert.strictEqual(fetchLog[0].url, "/api/auth/logout");
  assert.strictEqual(fetchLog[0].opts.credentials, "include");
  assert.strictEqual(fetchLog[0].opts.headers["X-CSRF-Token"], "csrf_live_3");
  assert.strictEqual(ctx.document.body.classList.contains("auth-locked"), true);
  assert.strictEqual(ctx._aaronfitAuthState.csrfToken, null);
  assert.strictEqual(storageWrites, 0);
  console.log("AUTH_UI_NODE_OK");
})();
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(app_js_path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("AUTH_UI_NODE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
