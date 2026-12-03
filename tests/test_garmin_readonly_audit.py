"""
tests/test_garmin_readonly_audit.py — Exhaustive mocked audit of Garmin read-only
mode (AARONFIT_GARMIN_READONLY=1):
1. All write paths blocked before any external HTTP call (POST, PUT, PATCH, DELETE).
2. Backend routes return controlled readonly_blocked responses and never create
   or mutate garmin_workout_sync records or duplicates.
3. Existing garmin_workout_sync states (pending, unknown, needs_review, uploaded,
   scheduled, failed) remain untouched; 'unknown' is never auto-retried.
4. Read operations (activities, profile, wellness, workout library, calendar,
   status, OAuth/Personal API token exchange) continue working normally.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import database
import garmin_client
import main


class _SpyClient:
    """Fake Garmin client that records any call so tests assert zero write calls."""

    def __init__(self):
        self.calls = []

    def connectapi(self, path, method="GET", **kwargs):
        self.calls.append(("connectapi", method, path, kwargs))
        if method == "GET" and path.startswith("/workout-service/workouts"):
            return [{"workoutId": 101, "workoutName": "Rodaje Base"}]
        if method == "GET" and path.startswith("/calendar-service/year/"):
            return {"calendarItems": [{"id": 9001, "itemType": "workout", "workoutId": 101, "date": "2026-12-03"}]}
        return {}

    def upload_workout(self, payload):
        self.calls.append(("upload_workout", "POST", "/workout-service/workout", payload))
        raise AssertionError("upload_workout must never be called in readonly mode")

    def schedule_workout(self, wid, sched_date):
        self.calls.append(("schedule_workout", "POST", f"/workout-service/schedule/{wid}", sched_date))
        raise AssertionError("schedule_workout must never be called in readonly mode")


class TestGarminReadOnlyAudit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_pg_url = database.DATABASE_URL
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "audit_readonly.db"
        database._DB_INITIALIZED = False
        database.init_db()
        self._auth_patch = patch.dict(
            os.environ,
            {
                "AARONFIT_SESSION_SECRET": "test-readonly-audit-secret",
                "AARONFIT_AUTH_USERNAME": "aaron",
                "AARONFIT_AUTH_PASSWORD": "test-readonly-pass",
            },
        )
        self._auth_patch.start()

    def tearDown(self):
        self._auth_patch.stop()
        database.LOCAL_DB_PATH = self._orig_db_path
        database._DB_INITIALIZED = self._orig_db_init
        database.DATABASE_URL = self._orig_pg_url
        self._tmp.cleanup()

    def _authed_client(self):
        client = TestClient(main.app)
        res = client.post("/api/auth/login", json={"username": "aaron", "password": "test-readonly-pass"})
        self.assertEqual(res.status_code, 200)
        client.headers["X-CSRF-Token"] = res.json()["csrf_token"]
        return client

    def test_api_call_blocks_all_write_methods_before_http(self):
        spy = _SpyClient()
        adapter = {"kind": "garminconnect", "client": spy}
        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}):
            for method, path in [
                ("POST", "/workout-service/workout"),
                ("PUT", "/workout-service/workout/101"),
                ("POST", "/workout-service/schedule/101"),
                ("PATCH", "/workout-service/workout/101"),
                ("DELETE", "/workout-service/workout/101"),
            ]:
                with self.assertRaises(RuntimeError) as ctx:
                    garmin_client._api_call(adapter, path, method=method, json_body={"test": True})
                self.assertIn("solo lectura", str(ctx.exception).lower())
        self.assertEqual(spy.calls, [])

    def test_sync_functions_and_routes_block_writes_with_zero_http_and_zero_db_mutation(self):
        spy = _SpyClient()
        client = self._authed_client()
        workout_payload = {
            "local_session_id": "weekly:2026-12-03:Carrera",
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-03",
            "titulo": "Rodaje 40 min",
            "phases": [{"nombre": "Base", "duracion_min": 40, "objetivo": "Z2"}],
        }

        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value={"kind": "garminconnect", "client": spy}), \
             patch.object(garmin_client, "has_garmin_write_session", return_value=True):
            # 1. Direct sync_workout_to_garmin_idempotent & send_workout_to_garmin_watch
            res1 = garmin_client.sync_workout_to_garmin_idempotent(workout_payload, target_date="2026-12-03", schedule=True)
            res2 = garmin_client.send_workout_to_garmin_watch(workout_payload)
            self.assertEqual(res1["status"], "readonly_blocked")
            self.assertEqual(res2["status"], "readonly_blocked")

            # 2. POST /api/garmin/send-workout
            r_send = client.post("/api/garmin/send-workout", json=workout_payload)
            self.assertEqual(r_send.status_code, 200)
            self.assertEqual(r_send.json()["status"], "readonly_blocked")
            self.assertIn("solo lectura", r_send.json()["message"].lower())

            # 3. POST /api/training/sync-garmin-calendar
            r_cal = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(r_cal.status_code, 200)
            body_cal = r_cal.json()
            self.assertEqual(body_cal["status"], "readonly_blocked")
            self.assertEqual(body_cal["scheduled_count"], 0)
            self.assertEqual(body_cal["sync_summary"]["uploaded_count"], 0)
            self.assertEqual(body_cal["sync_summary"]["scheduled_new_count"], 0)

        self.assertEqual(spy.calls, [])
        health = database.get_data_health_report()
        self.assertEqual(health["garmin_workout_sync"]["total_records"], 0)

    def test_existing_sync_states_untouched_and_unknown_not_retried(self):
        states = [
            ("sess-pending", "pending", "pending", None, None),
            ("sess-unknown", "unknown", "pending", None, None),
            ("sess-review", "needs_review", "needs_review", "201", None),
            ("sess-uploaded", "uploaded", "pending", "202", None),
            ("sess-scheduled", "uploaded", "scheduled", "203", "903"),
            ("sess-failed", "failed", "failed", None, None),
        ]
        for sess_id, up_st, sc_st, wid, sid in states:
            database.upsert_garmin_workout_sync(
                "acct-test",
                sess_id,
                f"fp-{sess_id}",
                f"hash-{sess_id}",
                garmin_workout_id=wid,
                garmin_schedule_id=sid,
                scheduled_date="2026-12-03",
                upload_status=up_st,
                schedule_status=sc_st,
                synced=(up_st == "uploaded" and sc_st == "scheduled"),
            )

        spy = _SpyClient()
        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value={"kind": "garminconnect", "client": spy}), \
             patch.object(garmin_client, "has_garmin_write_session", return_value=True):
            for sess_id, _, _, _, _ in states:
                res = garmin_client.sync_workout_to_garmin_idempotent(
                    {
                        "local_session_id": sess_id,
                        "tipo_sesion": "Carrera",
                        "fecha": "2026-12-03",
                        "titulo": f"Sesión {sess_id}",
                        "phases": [{"nombre": "Base", "duracion_min": 30, "objetivo": "Z2"}],
                    },
                    target_date="2026-12-03",
                    schedule=True,
                    garmin_account_id="acct-test",
                )
                self.assertEqual(res["status"], "readonly_blocked")

        # Verify zero Garmin calls (including zero retries for 'unknown') and intact states
        self.assertEqual(spy.calls, [])
        for sess_id, up_st, sc_st, wid, sid in states:
            rec = database.get_garmin_workout_sync("acct-test", sess_id)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["upload_status"], up_st)
            self.assertEqual(rec["schedule_status"], sc_st)
            self.assertEqual(rec["garmin_workout_id"], wid)
            self.assertEqual(rec["garmin_schedule_id"], sid)
        self.assertEqual(database.get_data_health_report()["garmin_workout_sync"]["total_records"], len(states))

    def test_reads_and_oauth_session_work_in_readonly_mode(self):
        spy = _SpyClient()
        adapter = {"kind": "garminconnect", "client": spy}

        fake_get_resp = MagicMock()
        fake_get_resp.status_code = 200
        fake_get_resp.json.return_value = [
            {
                "activityId": 777,
                "activityName": "Rodaje 10K",
                "activityType": {"typeKey": "running"},
                "startTimeLocal": "2026-12-01 08:00:00",
                "distance": 10000.0,
                "duration": 3000.0,
                "averageHR": 148,
            }
        ]

        fake_token_resp = MagicMock()
        fake_token_resp.status_code = 200
        fake_token_resp.text = "mock.jwt.token"

        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}):
            # 1. GET workout library & GET calendar through _api_call
            lib = garmin_client.list_garmin_workouts_paginated(adapter)
            cal = garmin_client.get_garmin_scheduled_workouts(adapter, "2026-12-01", "2026-12-07")
            self.assertEqual(len(lib), 1)
            self.assertEqual(len(cal), 1)

            # 2. Personal API token exchange (OAuth/JWT POST) & GET activities
            with patch.object(garmin_client, "get_saved_personal_key", return_value="GCDC_MOCK_KEY"), \
                 patch.object(garmin_client, "_personal_token_cache", {"token": None, "expires_at": 0.0}), \
                 patch("garmin_client.requests.post", return_value=fake_token_resp) as mock_post, \
                 patch("garmin_client.requests.get", return_value=fake_get_resp) as mock_get:
                tok = garmin_client._get_personal_api_token(force_refresh=True)
                self.assertEqual(tok, "mock.jwt.token")
                self.assertEqual(mock_post.call_count, 1)

                acts = garmin_client.get_garmin_history(limit=5)
                self.assertEqual(len(acts), 1)
                self.assertEqual(str(acts[0]["id"]), "777")
                self.assertGreaterEqual(mock_get.call_count, 1)

            # 3. GET profile & GET wellness (mocked endpoints)
            with patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
                 patch.object(garmin_client, "get_garmin_client", return_value=MagicMock(
                     get_user_profile=MagicMock(return_value={"userName": "aaron", "weight": 93000}),
                     connectapi=MagicMock(return_value={"totalKilocalories": 2500}),
                 )):
                prof = garmin_client.get_garmin_athlete_profile(use_cache=False)
                self.assertIsNotNone(prof)
                wellness = garmin_client.fetch_garmin_daily_wellness_raw("2026-12-03")
                self.assertIn("date", wellness)

            # 4. GET /api/garmin/status & GET /api/plan-semanal
            client = self._authed_client()
            with patch.object(garmin_client, "has_garmin_write_session", return_value=True), \
                 patch.object(garmin_client, "get_saved_personal_key", return_value=""), \
                 patch.object(garmin_client, "get_garmin_athlete_profile", return_value={"nombre": "Aarón"}):
                st = client.get("/api/garmin/status").json()
                self.assertTrue(st["connected"])
                self.assertTrue(st["readonly"])

                with patch.object(main, "get_intervals_history", return_value=[]):
                    plan_res = client.get("/api/plan-semanal")
                    self.assertEqual(plan_res.status_code, 200)
                    plan_json = plan_res.json()
                    self.assertTrue(plan_json["garmin_readonly"])
                    self.assertFalse(plan_json["garmin_write_ready"])

    def test_manual_fit_export_endpoint_still_works_in_readonly_mode(self):
        client = self._authed_client()
        workout_payload = {
            "tipo_sesion": "Carrera",
            "fecha": "2026-12-03",
            "titulo": "Rodaje Manual FIT",
            "phases": [{"nombre": "Base", "duracion_min": 30, "objetivo": "Z2"}],
        }
        with patch.dict(os.environ, {"AARONFIT_GARMIN_READONLY": "1"}):
            res = client.post("/api/garmin/export-fit", json=workout_payload)
            self.assertEqual(res.status_code, 200)
            self.assertTrue(len(res.content) > 0)

    def test_js_ui_buttons_and_handlers_enforce_readonly_and_block_fit_fallback(self):
        app_js_path = Path(__file__).resolve().parents[1] / "static" / "app.js"
        app_js = app_js_path.read_text(encoding="utf-8")

        # Every individual Garmin write button in templates must carry data-garmin-write-btn="true"
        for marker in (
            'id="btn-send-garmin-fuerza" data-garmin-write-btn="true"',
            'id="btn-send-garmin-carrera" data-garmin-write-btn="true"',
        ):
            self.assertIn(marker, app_js)
        self.assertGreaterEqual(app_js.count('data-garmin-write-btn="true"'), 6)

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");

function extractFn(name) {
  const re = new RegExp(`(?:async\\s+)?function\\s+${name}\\s*\\(`);
  const m = re.exec(src);
  if (!m) throw new Error("Function not found: " + name);
  const start = m.index;
  let i = src.indexOf("{", start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error("Unclosed function: " + name);
}

const fns = [
  "isGarminReadonlyActive",
  "applyGarminReadonlyButtonState",
  "syncGarminReadonlyButtons",
  "syncWeeklyPlanToGarmin",
  "exportWorkoutFitFile",
  "exportPlannedDayFit",
  "sendPlannedDayToGarmin",
  "sendWorkoutToGarminWatch",
].map(extractFn).join("\n\n");

function makeBtn(id) {
  const attrs = { "data-garmin-write-btn": "true" };
  return {
    id,
    disabled: false,
    title: "",
    textContent: "",
    style: {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
  };
}

const buttons = {
  "btn-sync-week-garmin": makeBtn("btn-sync-week-garmin"),
  "btn-send-garmin-fuerza": makeBtn("btn-send-garmin-fuerza"),
  "btn-send-garmin-carrera": makeBtn("btn-send-garmin-carrera"),
  "btn-plan-day-garmin": makeBtn("btn-plan-day-garmin"),
};

const fetchCalls = [];
const banners = [];
const clickedDownloads = [];

const sandbox = {
  window: { _garminReadonlyMode: true },
  state: { currentWorkout: { tipo_sesion: "Carrera", titulo: "Rodaje 40" } },
  _latestWeeklyPlan: {
    garmin_readonly: true,
    dias: [{ tipo: "Carrera", fecha: "2026-12-03", titulo: "Rodaje 40", phases: [] }],
  },
  _buildWorkoutFromPlannedDay: (d) => ({ tipo_sesion: d.tipo, fecha: d.fecha, titulo: d.titulo }),
  showSuccessBanner: (msg) => banners.push(msg),
  showLoading: () => {},
  renderWorkout: () => {},
  renderWeeklyPlan: () => {},
  switchTab: () => {},
  URL: {
    createObjectURL: () => "blob:mock-fit",
    revokeObjectURL: () => {},
  },
  document: {
    getElementById: (id) => buttons[id] || null,
    querySelectorAll: () => Object.values(buttons),
    createElement: () => ({
      click() { clickedDownloads.push(this.download); },
      remove() {},
    }),
    body: { appendChild: () => {} },
  },
  fetch: async (url, opts) => {
    fetchCalls.push({ url, opts });
    if (url === "/api/garmin/send-workout") {
      return { ok: true, json: async () => ({ status: "readonly_blocked" }) };
    }
    if (url === "/api/garmin/export-fit") {
      return { ok: true, blob: async () => ({ size: 128 }) };
    }
    return { ok: true, json: async () => ({}) };
  },
  aaronfitAuthFetch: async (url, opts) => sandbox.fetch(url, opts),
};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fns, sandbox);

(async () => {
  // 1. All write buttons disabled visually and functionally
  sandbox.syncGarminReadonlyButtons();
  for (const [id, btn] of Object.entries(buttons)) {
    assert.strictEqual(btn.disabled, true, `${id} must be disabled`);
    assert.strictEqual(btn.getAttribute("aria-disabled"), "true", `${id} aria-disabled`);
    assert.strictEqual(btn.style.opacity, "0.55", `${id} opacity`);
    assert.strictEqual(btn.style.cursor, "not-allowed", `${id} cursor`);
  }

  // 2. Direct JS calls in readonly mode make ZERO HTTP requests and ZERO .fit downloads
  await sandbox.sendPlannedDayToGarmin(0);
  await sandbox.sendWorkoutToGarminWatch();
  await sandbox.syncWeeklyPlanToGarmin();
  assert.strictEqual(fetchCalls.length, 0, "Zero fetch calls allowed in readonly mode");
  assert.strictEqual(clickedDownloads.length, 0, "Zero automatic FIT downloads in readonly mode");
  assert.strictEqual(buttons["btn-sync-week-garmin"].disabled, true, "sync-week remains disabled after finally");
  assert.ok(
    banners.every((m) => m === "Garmin está en modo solo lectura. No se pueden enviar entrenamientos"),
    "Expected exact readonly message"
  );

  // 3. Even if frontend flag was stale (false) and backend returns readonly_blocked, NEVER fall back to /api/garmin/export-fit
  sandbox.window._garminReadonlyMode = false;
  sandbox._latestWeeklyPlan.garmin_readonly = false;
  await sandbox.sendPlannedDayToGarmin(0);
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(fetchCalls[0].url, "/api/garmin/send-workout");
  assert.strictEqual(clickedDownloads.length, 0, "Must not auto-download FIT on readonly_blocked");
  assert.strictEqual(sandbox.window._garminReadonlyMode, true);

  // 4. Explicit manual FIT export still works even when readonly is active
  fetchCalls.length = 0;
  const okFit = await sandbox.exportPlannedDayFit(0);
  assert.strictEqual(okFit, true);
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(fetchCalls[0].url, "/api/garmin/export-fit");
  assert.strictEqual(clickedDownloads.length, 1);
  console.log(JSON.stringify({ ok: true, checkedButtons: Object.keys(buttons).length }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(app_js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node JS readonly check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        parsed = json.loads(proc.stdout.strip())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["checkedButtons"], 4)


if __name__ == "__main__":
    unittest.main()
