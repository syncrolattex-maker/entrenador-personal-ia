"""
device_providers.py — Multi-device OAuth2 abstraction & token encryption for AaronFit (Phase 1).

Defines the unified `DeviceProvider` interface for Garmin, Strava, COROS, Suunto, Polar,
and Wahoo, plus authenticated at-rest token encryption (`enc:v1:...`) using Python stdlib.
"""
from abc import ABC, abstractmethod
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode


def _get_token_master_key() -> bytes:
    raw = (
        os.getenv("AARONFIT_TOKEN_ENCRYPTION_KEY", "").strip()
        or os.getenv("SESSION_SECRET", "").strip()
        or os.getenv("AARONFIT_OWNER_PASSWORD_HASH", "").strip()
        or "aaronfit-dev-fallback-key-change-in-prod"
    )
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _derive_stream_key(master: bytes, nonce: bytes, length: int) -> bytes:
    blocks: List[bytes] = []
    counter = 0
    while sum(len(b) for b in blocks) < length:
        blocks.append(hmac.new(master, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_oauth_token(plaintext: Optional[str]) -> Optional[str]:
    """Encrypts and authenticates an OAuth token for DB storage (`enc:v1:<b64>`)."""
    if not plaintext:
        return None
    pt_bytes = plaintext.encode("utf-8")
    master = _get_token_master_key()
    nonce = secrets.token_bytes(16)
    stream = _derive_stream_key(master, nonce, len(pt_bytes))
    ct = bytes(a ^ b for a, b in zip(pt_bytes, stream))
    mac = hmac.new(master, b"v1:" + nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + mac + ct).decode("ascii")
    return f"enc:v1:{blob}"


def decrypt_oauth_token(ciphertext: Optional[str]) -> Optional[str]:
    """Verifies HMAC and decrypts an `enc:v1:` token string. Returns None if invalid/tampered."""
    if not ciphertext or not str(ciphertext).startswith("enc:v1:"):
        return None
    try:
        raw = base64.urlsafe_b64decode(str(ciphertext)[7:].encode("ascii"))
        if len(raw) < 48:
            return None
        nonce, mac, ct = raw[:16], raw[16:48], raw[48:]
        master = _get_token_master_key()
        expected_mac = hmac.new(master, b"v1:" + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected_mac):
            return None
        stream = _derive_stream_key(master, nonce, len(ct))
        pt = bytes(a ^ b for a, b in zip(ct, stream))
        return pt.decode("utf-8")
    except Exception:
        return None


def create_oauth_state(user_id: str, provider: str) -> str:
    """Creates a signed, short-lived OAuth state token bound to (user_id, provider)."""
    payload = json.dumps(
        {
            "u": str(user_id or "aaron").strip() or "aaron",
            "p": str(provider).strip().lower(),
            "n": secrets.token_hex(8),
            "ts": int(datetime.now(timezone.utc).timestamp()),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_get_token_master_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    return f"{b64}.{sig}"


def verify_oauth_state(state_token: str, max_age_sec: int = 900) -> Optional[Dict[str, str]]:
    """Verifies signed OAuth state and returns {'user_id', 'provider'} or None."""
    if not state_token or "." not in state_token:
        return None
    try:
        b64, sig = state_token.split(".", 1)
        expected = hmac.new(_get_token_master_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        ts = int(data.get("ts") or 0)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        if now_ts - ts > max_age_sec or ts > now_ts + 60:
            return None
        return {"user_id": str(data["u"]), "provider": str(data["p"])}
    except Exception:
        return None


def token_needs_refresh(expires_at_iso: Optional[str], margin_sec: int = 300) -> bool:
    if not expires_at_iso:
        return False
    try:
        exp = datetime.fromisoformat(str(expires_at_iso).replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) + timedelta(seconds=margin_sec) >= exp
    except Exception:
        return True


class DeviceProvider(ABC):
    """Unified OAuth2 & workout/activity contract for multi-device integrations."""

    provider_id: str = ""
    display_name: str = ""
    auth_url: str = ""
    token_url: str = ""
    default_scope: str = ""
    supports_read: bool = True
    supports_write: bool = False
    supports_webhooks: bool = False
    env_client_id_var: str = ""
    env_client_secret_var: str = ""

    def get_client_id(self) -> str:
        return os.getenv(self.env_client_id_var, "").strip() if self.env_client_id_var else ""

    def get_client_secret(self) -> str:
        return os.getenv(self.env_client_secret_var, "").strip() if self.env_client_secret_var else ""

    def is_configured(self) -> bool:
        return bool(self.get_client_id() and self.get_client_secret())

    def get_authorize_url(self, user_id: str, redirect_uri: str, state: Optional[str] = None) -> str:
        cid = self.get_client_id()
        if not cid:
            raise ValueError(f"{self.display_name} OAuth no configurado ({self.env_client_id_var}).")
        st = state or create_oauth_state(user_id, self.provider_id)
        params = {
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": self.default_scope,
            "state": st,
        }
        return f"{self.auth_url}?{urlencode(params)}"

    @abstractmethod
    def exchange_code(self, code: str, redirect_uri: str) -> Dict[str, Any]:
        ...

    @abstractmethod
    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        ...

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        raise NotImplementedError(f"{self.provider_id}.fetch_activities pendiente de Fase 2")

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError(f"{self.provider_id}.push_workout no soportado o pendiente de Fase 4")

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return None

    def describe(self) -> Dict[str, Any]:
        return {
            "provider": self.provider_id,
            "display_name": self.display_name,
            "configured": self.is_configured(),
            "supports_read": self.supports_read,
            "supports_write": self.supports_write,
            "supports_webhooks": self.supports_webhooks,
        }


class _StandardOAuth2Provider(DeviceProvider):
    def exchange_code(self, code: str, redirect_uri: str) -> Dict[str, Any]:
        raise NotImplementedError(f"{self.provider_id} token exchange se implementa en Fase 2")

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        raise NotImplementedError(f"{self.provider_id} token refresh se implementa en Fase 2")


class StravaOAuthProvider(_StandardOAuth2Provider):
    provider_id = "strava"
    display_name = "Strava"
    auth_url = "https://www.strava.com/oauth/authorize"
    token_url = "https://www.strava.com/oauth/token"
    default_scope = "read,activity:read_all"
    supports_read = True
    supports_write = False
    supports_webhooks = True
    env_client_id_var = "STRAVA_CLIENT_ID"
    env_client_secret_var = "STRAVA_CLIENT_SECRET"


class GarminOfficialProvider(_StandardOAuth2Provider):
    provider_id = "garmin"
    display_name = "Garmin Connect"
    auth_url = "https://connect.garmin.com/oauth2Confirm"
    token_url = "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    default_scope = "ACTIVITY_EXPORT TRAINING_WRITE"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    env_client_id_var = "GARMIN_CLIENT_ID"
    env_client_secret_var = "GARMIN_CLIENT_SECRET"


class CorosOAuthProvider(_StandardOAuth2Provider):
    provider_id = "coros"
    display_name = "COROS"
    auth_url = "https://open.coros.com/oauth2/authorize"
    token_url = "https://open.coros.com/oauth2/accesstoken"
    default_scope = "workout:read workout:write"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    env_client_id_var = "COROS_CLIENT_ID"
    env_client_secret_var = "COROS_CLIENT_SECRET"


class SuuntoOAuthProvider(_StandardOAuth2Provider):
    provider_id = "suunto"
    display_name = "Suunto"
    auth_url = "https://cloudapi-oauth.suunto.com/oauth/authorize"
    token_url = "https://cloudapi-oauth.suunto.com/oauth/token"
    default_scope = "workout"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    env_client_id_var = "SUUNTO_CLIENT_ID"
    env_client_secret_var = "SUUNTO_CLIENT_SECRET"


class PolarOAuthProvider(_StandardOAuth2Provider):
    provider_id = "polar"
    display_name = "Polar Flow"
    auth_url = "https://flow.polar.com/oauth2/authorization"
    token_url = "https://polarremote.com/v2/oauth2/token"
    default_scope = "accesslink.read_all"
    supports_read = True
    supports_write = False
    supports_webhooks = True
    env_client_id_var = "POLAR_CLIENT_ID"
    env_client_secret_var = "POLAR_CLIENT_SECRET"


class WahooOAuthProvider(_StandardOAuth2Provider):
    provider_id = "wahoo"
    display_name = "Wahoo Fitness"
    auth_url = "https://api.wahooligan.com/oauth/authorize"
    token_url = "https://api.wahooligan.com/oauth/token"
    default_scope = "user_read workouts_read workouts_write"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    env_client_id_var = "WAHOO_CLIENT_ID"
    env_client_secret_var = "WAHOO_CLIENT_SECRET"


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: Dict[str, DeviceProvider] = {
            p.provider_id: p
            for p in (
                GarminOfficialProvider(),
                StravaOAuthProvider(),
                CorosOAuthProvider(),
                SuuntoOAuthProvider(),
                PolarOAuthProvider(),
                WahooOAuthProvider(),
            )
        }

    def get(self, provider_id: str) -> Optional[DeviceProvider]:
        return self._providers.get(str(provider_id or "").strip().lower())

    def list_providers(self) -> List[Dict[str, Any]]:
        return [p.describe() for p in self._providers.values()]

    def get_user_provider_matrix(self, user_id: str) -> List[Dict[str, Any]]:
        import database

        conns = {c["provider"]: c for c in database.get_device_connections(user_id=user_id)}
        matrix: List[Dict[str, Any]] = []
        for pid, prov in self._providers.items():
            row = conns.get(pid)
            info = prov.describe()
            info.update({
                "connected": bool(row and row.get("status") == "connected"),
                "status": row.get("status") if row else "disconnected",
                "auth_type": row.get("auth_type") if row else None,
                "account_label": row.get("account_label") if row else None,
                "expires_at": row.get("expires_at") if row else None,
                "last_sync_at": row.get("last_sync_at") if row else None,
                "last_error": row.get("last_error") if row else None,
            })
            matrix.append(info)
        return matrix


REGISTRY = ProviderRegistry()
