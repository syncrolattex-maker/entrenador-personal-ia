import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

import auth
import database
import device_providers
import garmin_client
import main


def _mock_resp(ok=True, status_code=200, json_data=None, content_bytes=None):
    m = MagicMock()
    m.ok = ok
    m.status_code = status_code
    if json_data is not None:
        m.json.return_value = json_data
        raw = json.dumps(json_data).encode("utf-8")
        m.content = raw if content_bytes is None else content_bytes
    else:
        m.json.return_value = {}
        m.content = b"" if content_bytes is None else content_bytes
    return m


class TestGarminOfficialOAuth2AndCompliance(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        self._orig_token_dir = garmin_client.TOKEN_DIR
        self._orig_key_file = garmin_client.PERSONAL_KEY_FILE
        self._orig_readonly = os.environ.get("AARONFIT_GARMIN_READONLY")
        self._orig_webhook_secret = os.environ.get("AARONFIT_WEBHOOK_SECRET")
        self._orig_cid = os.environ.get("GARMIN_CLIENT_ID")
        self._orig_csec = os.environ.get("GARMIN_CLIENT_SECRET")

        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_garmin_oauth2.db"
        garmin_client.TOKEN_DIR = Path(self._tmp_dir.name) / "gtokens"
        garmin_client.PERSONAL_KEY_FILE = Path(self._tmp_dir.name) / "gkey"
        database._DB_INITIALIZED = False
        database.init_db()
        os.environ.pop("AARONFIT_WEBHOOK_SECRET", None)
        garmin_client._GARTH_CLIENT_CACHE["raw"] = None
        garmin_client._GARTH_CLIENT_CACHE["client"] = None
        garmin_client._GARTH_CLIENT_CACHE_BY_USER.clear()
        garmin_client._personal_token_cache["token"] = None
        garmin_client._personal_token_cache["expires_at"] = 0.0
        garmin_client._PERSONAL_TOKEN_CACHE_BY_USER.clear()
        main.invalidate_dashboard_cache()

    def tearDown(self):
        main.app.dependency_overrides.clear()
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        garmin_client.TOKEN_DIR = self._orig_token_dir
        garmin_client.PERSONAL_KEY_FILE = self._orig_key_file
        if self._orig_readonly is None:
            os.environ.pop("AARONFIT_GARMIN_READONLY", None)
        else:
            os.environ["AARONFIT_GARMIN_READONLY"] = self._orig_readonly
        if self._orig_webhook_secret is None:
            os.environ.pop("AARONFIT_WEBHOOK_SECRET", None)
        else:
            os.environ["AARONFIT_WEBHOOK_SECRET"] = self._orig_webhook_secret
        if self._orig_cid is None:
            os.environ.pop("GARMIN_CLIENT_ID", None)
        else:
            os.environ["GARMIN_CLIENT_ID"] = self._orig_cid
        if self._orig_csec is None:
            os.environ.pop("GARMIN_CLIENT_SECRET", None)
        else:
            os.environ["GARMIN_CLIENT_SECRET"] = self._orig_csec
        self._tmp_dir.cleanup()

    def test_01_pkce_s256_authorize_and_exchange_code(self):
        os.environ["GARMIN_CLIENT_ID"] = "garmin-test-cid"
        os.environ["GARMIN_CLIENT_SECRET"] = "garmin-test-csec"
        prov = device_providers.REGISTRY.get("garmin")
        url = prov.get_authorize_url("aaron", "https://entrenador-personal-ia-six.vercel.app/api/devices/garmin/callback")
        parsed = urlparse(url)
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", "https://connect.garmin.com/oauth2Confirm")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["client_id"], ["garmin-test-cid"])
        self.assertEqual(qs["code_challenge_method"], ["S256"])
        state = qs["state"][0]
        expected_verifier = device_providers.derive_oauth_pkce_verifier(state)
        self.assertGreaterEqual(len(expected_verifier), 43)
        expected_challenge = device_providers.compute_pkce_s256_challenge(expected_verifier)
        self.assertEqual(qs["code_challenge"], [expected_challenge])

        captured_post = {}

        def _fake_post(post_url, data=None, timeout=None, **kwargs):
            captured_post["url"] = post_url
            captured_post["data"] = data
            return _mock_resp(
                ok=True,
                status_code=200,
                json_data={"access_token": "garmin_atk_1", "refresh_token": "garmin_rtk_1", "expires_in": 3600},
            )

        with patch("device_providers.requests.post", side_effect=_fake_post):
            tok = prov.exchange_code("auth-code-xyz", "https://entrenador-personal-ia-six.vercel.app/api/devices/garmin/callback", state=state)

        self.assertEqual(captured_post["url"], "https://diauth.garmin.com/di-oauth2-service/oauth/token")
        self.assertEqual(captured_post["data"]["code_verifier"], expected_verifier)
        self.assertEqual(captured_post["data"]["grant_type"], "authorization_code")
        self.assertEqual(tok["access_token"], "garmin_atk_1")
        self.assertEqual(tok["refresh_token"], "garmin_rtk_1")

    def test_02_on_connected_populates_garmin_user_id_and_permissions(self):
        prov = device_providers.REGISTRY.get("garmin")

        def _fake_get(get_url, headers=None, timeout=None, **kwargs):
            if get_url.endswith("/user/id"):
                return _mock_resp(ok=True, status_code=200, json_data={"userId": "garmin-ext-42"})
            if get_url.endswith("/user/permissions"):
                return _mock_resp(ok=True, status_code=200, json_data=["ACTIVITY_EXPORT", "WORKOUT_IMPORT"])
            return _mock_resp(ok=False, status_code=404)

        with patch("device_providers.requests.get", side_effect=_fake_get):
            out = prov.on_connected("aaron", "bearer-tok-1", {"access_token": "bearer-tok-1"})

        self.assertEqual(out["external_user_id"], "garmin-ext-42")
        self.assertEqual(out["scopes"], "ACTIVITY_EXPORT WORKOUT_IMPORT")

    def test_03_official_oauth2_training_api_v2_sync_without_garth(self):
        os.environ["AARONFIT_GARMIN_READONLY"] = "0"
        exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        database.upsert_device_connection_oauth(
            "aaron",
            "garmin",
            status="connected",
            auth_type="oauth2",
            account_label="Garmin (ext)",
            access_token_enc=device_providers.encrypt_oauth_token("official-bearer-xyz"),
            refresh_token_enc=device_providers.encrypt_oauth_token("official-refresh-xyz"),
            expires_at=exp_iso,
            external_user_id="garmin-ext-77",
            scopes="ACTIVITY_EXPORT TRAINING_WRITE",
        )

        calls = []

        def _fake_request(method, url, headers=None, json=None, params=None, timeout=None):
            calls.append((method, url, headers, json, params))
            if method == "GET" and url.endswith("/training-api/workout/v2/workouts"):
                return _mock_resp(ok=False, status_code=404, json_data={})
            if method == "GET" and url.endswith("/training-api/schedule/"):
                return _mock_resp(ok=True, status_code=200, json_data=[])
            if method == "POST" and url.endswith("/training-api/workout/v2/workout"):
                return _mock_resp(ok=True, status_code=201, json_data={"workoutId": 99001})
            if method == "POST" and url.endswith("/training-api/schedule/"):
                return _mock_resp(ok=True, status_code=200, json_data={"scheduleId": 77001})
            return _mock_resp(ok=False, status_code=404, json_data={})

        with patch("garmin_client._get_garth_client", return_value=None), \
             patch("garmin_client.get_garmin_client", return_value=None), \
             patch("requests.request", side_effect=_fake_request):
            self.assertTrue(garmin_client.has_garmin_write_session("aaron"))
            adapter = garmin_client._get_active_write_adapter("aaron")
            self.assertIsNotNone(adapter)
            self.assertEqual(adapter["kind"], "official_oauth2")

            res = garmin_client.sync_workout_to_garmin_idempotent(
                {
                    "id": "runna_1",
                    "titulo": "Rodaje Base",
                    "tipo_sesion": "Carrera",
                    "fecha": "2026-12-12",
                    "duracion_min": 45,
                    "distancia_km": 8.0,
                },
                target_date="2026-12-12",
                schedule=True,
                owner_id="aaron",
            )

        self.assertEqual(res["status"], "sent")
        self.assertEqual(str(res["workout_id"]), "99001")
        self.assertEqual(str(res["schedule_id"]), "77001")
        post_urls = [(m, u) for (m, u, _, _, _) in calls if m == "POST"]
        self.assertIn(("POST", "https://apis.garmin.com/training-api/workout/v2/workout"), post_urls)
        self.assertIn(("POST", "https://apis.garmin.com/training-api/schedule/"), post_urls)
        for _, _, hdrs, _, _ in calls:
            self.assertEqual(hdrs.get("Authorization"), "Bearer official-bearer-xyz")

    def test_04_disconnect_calls_garmin_deregistration(self):
        exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        database.upsert_device_connection_oauth(
            "aaron",
            "garmin",
            status="connected",
            auth_type="oauth2",
            access_token_enc=device_providers.encrypt_oauth_token("official-del-tok"),
            expires_at=exp_iso,
            external_user_id="garmin-ext-88",
        )
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        del_calls = []

        def _fake_delete(url, headers=None, timeout=None):
            del_calls.append((url, headers))
            return _mock_resp(ok=True, status_code=204, content_bytes=b"")

        with patch("device_providers.requests.delete", side_effect=_fake_delete):
            res = client.delete("/api/devices/garmin")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(del_calls), 1)
        self.assertEqual(del_calls[0][0], "https://apis.garmin.com/wellness-api/rest/user/registration")
        self.assertEqual(del_calls[0][1]["Authorization"], "Bearer official-del-tok")
        row = database.get_device_connection_oauth("aaron", "garmin")
        self.assertEqual(row["status"], "disconnected")
        self.assertIsNone(row["access_token_enc"])

    def test_05_garmin_compliance_webhooks_deregistration_and_permissions(self):
        database.upsert_device_connection_oauth(
            "aaron",
            "garmin",
            status="connected",
            auth_type="oauth2",
            access_token_enc=device_providers.encrypt_oauth_token("secret-atk"),
            external_user_id="garmin-u-99",
            scopes="ACTIVITY_EXPORT TRAINING_WRITE",
            metadata={"keep": "yes"},
        )
        client = TestClient(main.app)

        # Empty health/verification ping
        r_empty = client.post("/api/webhooks/garmin/deregistration", json={"deregistrations": []})
        self.assertEqual(r_empty.status_code, 200)
        self.assertEqual(r_empty.json()["processed"], 0)

        # Revoke all permissions
        r_perm_rev = client.post(
            "/api/webhooks/garmin/permissions",
            json={"userPermissionsChange": [{"userId": "garmin-u-99", "permissions": []}]},
        )
        self.assertEqual(r_perm_rev.status_code, 200)
        self.assertEqual(r_perm_rev.json()["processed"], 1)
        row_rev = database.get_device_connection_oauth("aaron", "garmin")
        self.assertEqual(row_rev["status"], "revoked")
        self.assertIsNotNone(row_rev["access_token_enc"])

        # Restore permission
        r_perm_ok = client.post(
            "/api/webhooks/garmin/permissions",
            json={"userPermissionsChange": [{"userId": "garmin-u-99", "permissions": ["ACTIVITY_EXPORT"]}]},
        )
        self.assertEqual(r_perm_ok.status_code, 200)
        row_ok = database.get_device_connection_oauth("aaron", "garmin")
        self.assertEqual(row_ok["status"], "connected")
        self.assertEqual(row_ok["scopes"], "ACTIVITY_EXPORT")
        self.assertEqual(json.loads(row_ok["metadata_json"]).get("keep"), "yes")

        # Deregister user
        r_dereg = client.post(
            "/api/webhooks/garmin/deregistration",
            json={"deregistrations": [{"userId": "garmin-u-99", "userAccessToken": "old-tok"}]},
        )
        self.assertEqual(r_dereg.status_code, 200)
        self.assertEqual(r_dereg.json()["processed"], 1)
        row_del = database.get_device_connection_oauth("aaron", "garmin")
        self.assertEqual(row_del["status"], "disconnected")
        self.assertIsNone(row_del["access_token_enc"])

    def test_06_public_privacy_endpoints_return_200_without_auth(self):
        client = TestClient(main.app)
        for path in ("/privacy", "/privacidad"):
            res = client.get(path)
            self.assertEqual(res.status_code, 200, f"{path} failed: {res.status_code}")
            self.assertIn("Garmin", res.text)
            self.assertIn("OAuth", res.text)

    def test_07_fastapi_garmin_authorize_and_callback_end_to_end(self):
        os.environ["GARMIN_CLIENT_ID"] = "garmin-e2e-cid"
        os.environ["GARMIN_CLIENT_SECRET"] = "garmin-e2e-csec"
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        r_auth = client.get("/api/devices/garmin/authorize")
        self.assertEqual(r_auth.status_code, 200)
        auth_url = r_auth.json()["authorize_url"]
        qs = parse_qs(urlparse(auth_url).query)
        state = qs["state"][0]
        expected_verifier = device_providers.derive_oauth_pkce_verifier(state)

        captured_token_post = {}

        def _fake_post(post_url, data=None, timeout=None, **kwargs):
            captured_token_post["url"] = post_url
            captured_token_post["data"] = data
            return _mock_resp(
                ok=True,
                status_code=200,
                json_data={"access_token": "e2e-atk", "refresh_token": "e2e-rtk", "expires_in": 3600},
            )

        def _fake_get(get_url, headers=None, timeout=None, **kwargs):
            if get_url.endswith("/user/id"):
                return _mock_resp(ok=True, status_code=200, json_data={"userId": "garmin-e2e-uid"})
            if get_url.endswith("/user/permissions"):
                return _mock_resp(ok=True, status_code=200, json_data=["ACTIVITY_EXPORT", "TRAINING_WRITE"])
            return _mock_resp(ok=False, status_code=404)

        with patch("device_providers.requests.post", side_effect=_fake_post), \
             patch("device_providers.requests.get", side_effect=_fake_get):
            r_cb = client.get(f"/api/devices/garmin/callback?code=e2e-code&state={state}&format=json")

        self.assertEqual(r_cb.status_code, 200)
        self.assertEqual(r_cb.json()["connected"], True)
        self.assertEqual(captured_token_post["data"]["code_verifier"], expected_verifier)
        row = database.get_device_connection_oauth("aaron", "garmin")
        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["auth_type"], "oauth2")
        self.assertEqual(row["external_user_id"], "garmin-e2e-uid")
        self.assertEqual(row["scopes"], "ACTIVITY_EXPORT TRAINING_WRITE")
        self.assertEqual(device_providers.decrypt_oauth_token(row["access_token_enc"]), "e2e-atk")


if __name__ == "__main__":
    unittest.main()
