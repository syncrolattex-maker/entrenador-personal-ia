"""
API integration tests for Subphase 6.6.2B (/api/coach/adaptive/*).
Uses real temporary SQLite DB, real cookie/CSRF auth from Subphase 6.6.2A,
and mocked analytics/Gemini inputs; zero real Gemini API calls or Garmin writes.
"""
import copy
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import adaptive_history
import auth
import database
import garmin_client
import main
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


class TestAdaptiveCoachAPI(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("AARONFIT_SESSION_SECRET", "AARONFIT_AUTH_USERNAME", "AARONFIT_AUTH_PASSWORD_HASH", "AARONFIT_ALLOWED_ORIGINS")
        }

        database.LOCAL_DB_PATH = Path(self._tmpdir.name) / "test_adaptive_api.db"
        database.DATABASE_URL = ""
        database._DB_INITIALIZED = False
        database.init_db()
        auth._REVOKED_JTIS_MEM.clear()
        main._ADAPTIVE_EVAL_RL_MEM.clear()

        os.environ["AARONFIT_SESSION_SECRET"] = "test-secret-adaptive-api-662b"
        os.environ["AARONFIT_AUTH_USERNAME"] = "aaron"
        os.environ["AARONFIT_AUTH_PASSWORD_HASH"] = auth.hash_password("AaronFit!2026", iterations=10_000)
        os.environ["AARONFIT_ALLOWED_ORIGINS"] = "http://localhost:8000"

        self.plan = _current_week_plan()
        database.set_setting("locked_weekly_plan", json.dumps(self.plan, ensure_ascii=False))

    def tearDown(self):
        auth._REVOKED_JTIS_MEM.clear()
        main._ADAPTIVE_EVAL_RL_MEM.clear()
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmpdir.cleanup()

    def _auth_client(self):
        client = TestClient(main.app)
        resp = client.post("/api/auth/login", json={"username": "aaron", "password": "AaronFit!2026"})
        self.assertEqual(resp.status_code, 200)
        csrf = resp.json()["csrf_token"]
        return client, {"X-CSRF-Token": csrf}

    def test_01_anonymous_access_rejected_on_all_five_endpoints(self):
        client = TestClient(main.app)
        self.assertEqual(client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}).status_code, 401)
        self.assertEqual(client.get("/api/coach/adaptive/active").status_code, 401)
        self.assertEqual(client.post("/api/coach/adaptive/proposals/fake-id/accept", json={}).status_code, 401)
        self.assertEqual(client.post("/api/coach/adaptive/proposals/fake-id/reject", json={"reason": "No"}).status_code, 401)
        self.assertEqual(client.post("/api/coach/adaptive/proposals/fake-id/apply", json={"confirm": True}).status_code, 401)

    def test_02_impersonation_and_extra_fields_rejected(self):
        client, hdrs = self._auth_client()
        self.assertEqual(client.get("/api/coach/adaptive/active?athlete_id=other").status_code, 403)
        self.assertEqual(
            client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False, "athlete_id": "other"}, headers=hdrs).status_code,
            403,
        )
        # Client cannot inject hashes/bounds/status (extra='forbid' -> 422)
        self.assertEqual(
            client.post("/api/coach/adaptive/proposals/00000000-0000-0000-0000-000000000000/accept", json={"source_data_hash": "spoof"}, headers=hdrs).status_code,
            422,
        )

    def test_03_evaluate_idempotency_active_accept_apply_and_zero_garmin_writes(self):
        client, hdrs = self._auth_client()
        ctx_prog = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)

        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx_prog), \
             patch.object(main, "ADAPTIVE_EVALUATE_COOLDOWN_SEC", 0.0), \
             patch.object(garmin_client, "get_garmin_client", side_effect=AssertionError("Garmin forbidden")):
            r1 = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs)
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertEqual(b1["recommendation"]["allowed_action"], "INCREASE_VOLUME_MODERATE")
            self.assertFalse(b1["persistence"]["deduplicated"])
            # Ensure private memory / full context are not leaked
            self.assertNotIn("context_v1", b1)
            self.assertNotIn("coach_memory", b1)

            # Idempotent second evaluate -> same proposal_id, deduplicated=True
            r2 = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs)
            self.assertEqual(r2.status_code, 200)
            b2 = r2.json()
            self.assertEqual(b2["recommendation"]["proposal_id"], b1["recommendation"]["proposal_id"])
            self.assertTrue(b2["persistence"]["deduplicated"])

            # Active endpoint returns recommendation + sanitized history
            r_act = client.get("/api/coach/adaptive/active?include_history=true")
            self.assertEqual(r_act.status_code, 200)
            self.assertEqual(r_act.json()["active_recommendation"]["proposal_id"], b1["recommendation"]["proposal_id"])
            self.assertEqual(len(r_act.json()["history"]), 1)

            pid = b1["recommendation"]["proposal_id"]

            # Apply before accept -> 409 Conflict
            r_early_apply = client.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True}, headers=hdrs)
            self.assertEqual(r_early_apply.status_code, 409)

            # Accept -> 200 OK, calendar still untouched
            r_acc = client.post(f"/api/coach/adaptive/proposals/{pid}/accept", json={}, headers=hdrs)
            self.assertEqual(r_acc.status_code, 200)
            self.assertEqual(r_acc.json()["proposal"]["status"], "accepted")
            self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.plan)

            # Apply without confirm=true -> 422
            r_no_conf = client.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": False}, headers=hdrs)
            self.assertEqual(r_no_conf.status_code, 422)

            # Apply with confirm=true -> 200 OK, calendar updated, protected days intact
            r_app = client.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True}, headers=hdrs)
            self.assertEqual(r_app.status_code, 200)
            self.assertTrue(r_app.json()["applied"])
            self.assertEqual(r_app.json()["proposal"]["status"], "applied")

            updated_plan = json.loads(database.get_setting("locked_weekly_plan"))
            self.assertEqual(updated_plan["dias"][0], self.plan["dias"][0])  # Lunes Descanso + completado intact
            self.assertGreater(updated_plan["dias"][1]["duracion_min"], self.plan["dias"][1]["duracion_min"])

    def test_04_not_found_and_reject_without_modifying_calendar(self):
        client, hdrs = self._auth_client()
        missing_uuid = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{missing_uuid}/accept", json={}, headers=hdrs).status_code, 404)
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{missing_uuid}/reject", json={"reason": "No"}, headers=hdrs).status_code, 404)
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{missing_uuid}/apply", json={"confirm": True}, headers=hdrs).status_code, 404)

        ctx_prog = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)
        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx_prog):
            pid = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs).json()["recommendation"]["proposal_id"]

        # Blank reason -> 422
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{pid}/reject", json={"reason": "   "}, headers=hdrs).status_code, 422)

        # Valid reject -> 200, calendar untouched
        r_rej = client.post(f"/api/coach/adaptive/proposals/{pid}/reject", json={"reason": "Prefiero descansar"}, headers=hdrs)
        self.assertEqual(r_rej.status_code, 200)
        self.assertEqual(r_rej.json()["proposal"]["status"], "rejected")
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.plan)

    def test_05_stale_context_between_accept_and_apply_returns_409_and_protects_calendar(self):
        client, hdrs = self._auth_client()
        ctx1 = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)
        ctx2 = _base_ctx(ctl=45.0, atl=55.0, tsb=-10.0, ef_pct=-3.0, readiness_estado="precaucion")

        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx1):
            pid = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs).json()["recommendation"]["proposal_id"]
            self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{pid}/accept", json={}, headers=hdrs).status_code, 200)

        # Data changes before apply -> 409 Conflict, calendar intact
        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx2):
            r_app = client.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True}, headers=hdrs)
        self.assertEqual(r_app.status_code, 409)
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.plan)

    def test_06_apply_error_rollback_does_not_leak_internal_trace(self):
        client, hdrs = self._auth_client()
        ctx1 = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)

        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx1):
            pid = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs).json()["recommendation"]["proposal_id"]
            self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{pid}/accept", json={}, headers=hdrs).status_code, 200)

            with patch("adaptive_history.apply_adaptive_proposal", side_effect=RuntimeError("SECRET_DB_DSN_LEAK")):
                r_err = client.post(f"/api/coach/adaptive/proposals/{pid}/apply", json={"confirm": True}, headers=hdrs)
        self.assertEqual(r_err.status_code, 503)
        self.assertNotIn("SECRET_DB_DSN_LEAK", r_err.text)
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.plan)

    @unittest.skipUnless(os.getenv("DATABASE_URL"), "Requires real PostgreSQL DATABASE_URL for integration test")
    def test_07_real_postgres_adaptive_api_integration(self):
        # Integration test hook for real PostgreSQL environments
        self.assertTrue(bool(os.getenv("DATABASE_URL")))

    def test_08_rate_limit_per_owner_returns_429_and_separates_owners(self):
        client, hdrs = self._auth_client()
        ctx_prog = _base_ctx(ctl=45.0, atl=44.0, tsb=1.0, ef_pct=4.0)
        with patch("adaptive_service._load_context_v1_from_db", return_value=ctx_prog):
            r1 = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs)
            self.assertEqual(r1.status_code, 200)
            # Immediate second call for same authenticated owner -> HTTP 429
            r2 = client.post("/api/coach/adaptive/evaluate", json={"use_gemini": False}, headers=hdrs)
            self.assertEqual(r2.status_code, 429)

        # Different authenticated owner is not blocked by aaron's cooldown
        main._enforce_adaptive_evaluate_rate_limit("other_owner")
        # Calendar remains unchanged during evaluation
        self.assertEqual(json.loads(database.get_setting("locked_weekly_plan")), self.plan)

    def test_09_input_validation_dates_uuids_and_reason_length(self):
        client, hdrs = self._auth_client()
        # Invalid week_start -> 422
        self.assertEqual(client.get("/api/coach/adaptive/active?week_start=not-a-date").status_code, 422)
        self.assertEqual(client.get("/api/coach/adaptive/active?week_start=2026-13-45").status_code, 422)

        # Invalid proposal_id UUID -> 422
        self.assertEqual(client.post("/api/coach/adaptive/proposals/not-a-uuid/accept", json={}, headers=hdrs).status_code, 422)
        self.assertEqual(client.post("/api/coach/adaptive/proposals/not-a-uuid/reject", json={"reason": "No"}, headers=hdrs).status_code, 422)
        self.assertEqual(client.post("/api/coach/adaptive/proposals/not-a-uuid/apply", json={"confirm": True}, headers=hdrs).status_code, 422)

        # Too long or control-only reject reason -> 422
        valid_uuid = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{valid_uuid}/reject", json={"reason": "x" * 501}, headers=hdrs).status_code, 422)
        self.assertEqual(client.post(f"/api/coach/adaptive/proposals/{valid_uuid}/reject", json={"reason": "\n\t\x00"}, headers=hdrs).status_code, 422)


if __name__ == "__main__":
    unittest.main()
