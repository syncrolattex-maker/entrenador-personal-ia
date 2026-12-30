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
import re
import secrets
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
import requests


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


def derive_oauth_pkce_verifier(state_token: str) -> str:
    """Derives a deterministic RFC 7636 PKCE code_verifier bound to signed OAuth state."""
    sig_bytes = hmac.new(
        _get_token_master_key(),
        f"pkce:{state_token}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii")


def compute_pkce_s256_challenge(code_verifier: str) -> str:
    """Computes RFC 7636 S256 code_challenge from code_verifier."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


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


def _parse_iso_duration_sec(raw: str) -> float:
    """Parses ISO-8601 duration (e.g. 'PT1H15M30S') into seconds."""
    if not raw:
        return 0.0
    m = re.match(r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", raw.strip().upper())
    if not m:
        try:
            return float(raw)
        except Exception:
            return 0.0
    days, hrs, mins, secs = m.groups()
    return (
        float(days or 0) * 86400.0
        + float(hrs or 0) * 3600.0
        + float(mins or 0) * 60.0
        + float(secs or 0)
    )


def _sanitize_provider_error(msg: Optional[str]) -> Optional[str]:
    """Strips tokens, secrets, and query credentials before storing or returning provider errors."""
    if not msg:
        return None
    text = str(msg).strip()
    text = re.sub(r"Bearer\s+[A-Za-z0-9\-._~+/=]+", "Bearer [REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"Basic\s+[A-Za-z0-9+/=]+", "Basic [REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"apikey:[^\s\"'&]+", "apikey:[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"GCDC_[A-Za-z0-9\-._~+/=]+", "GCDC_[REDACTED]", text)
    text = re.sub(
        r"((?:access_token|refresh_token|client_secret|code|token|key)=)[^&\s]+",
        r"\1[REDACTED]",
        text,
        flags=re.IGNORECASE,
    )
    return text[:240]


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
    supports_wellness: bool = False
    env_client_id_var: str = ""
    env_client_secret_var: str = ""

    def get_client_id(self) -> str:
        return os.getenv(self.env_client_id_var, "").strip() if self.env_client_id_var else ""

    def get_client_secret(self) -> str:
        return os.getenv(self.env_client_secret_var, "").strip() if self.env_client_secret_var else ""

    def is_configured(self) -> bool:
        return bool(self.get_client_id() and self.get_client_secret())

    def is_connectable(self) -> bool:
        return self.is_configured()

    def availability(self) -> str:
        return "ready" if self.is_connectable() else "pending_credentials"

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
    def exchange_code(self, code: str, redirect_uri: str, state: Optional[str] = None) -> Dict[str, Any]:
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

    def on_connected(self, user_id: str, access_token: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
        """Optional hook run after OAuth exchange to register/verify account before marking connected."""
        return token_data

    def revoke_token(self, access_token: str, external_user_id: Optional[str] = None) -> bool:
        """Optional hook run on disconnect to revoke token at upstream provider."""
        return False

    def describe(self) -> Dict[str, Any]:
        return {
            "provider": self.provider_id,
            "display_name": self.display_name,
            "configured": self.is_configured(),
            "connectable": self.is_connectable(),
            "availability": self.availability(),
            "supports_read": self.supports_read,
            "supports_write": self.supports_write,
            "supports_webhooks": self.supports_webhooks,
            "supports_wellness": self.supports_wellness,
        }


class _StandardOAuth2Provider(DeviceProvider):
    def _parse_token_response(self, data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = data.get("access_token") or (data.get("data") or {}).get("access_token")
        if not access_token:
            raise ValueError(f"{self.display_name} no devolvió access_token.")
        refresh_token = data.get("refresh_token") or (data.get("data") or {}).get("refresh_token")
        expires_in = data.get("expires_in") or (data.get("data") or {}).get("expires_in")
        expires_at = data.get("expires_at")
        exp_iso: Optional[str] = None
        if expires_at is not None:
            try:
                exp_iso = datetime.fromtimestamp(int(expires_at), tz=timezone.utc).isoformat()
            except Exception:
                exp_iso = str(expires_at)
        elif expires_in is not None:
            try:
                exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))).isoformat()
            except Exception:
                exp_iso = None

        athlete = data.get("athlete") or {}
        ext_uid = (
            data.get("x_user_id")
            or data.get("openId")
            or (data.get("data") or {}).get("openId")
            or athlete.get("id")
            or data.get("user")
        )
        label = (
            athlete.get("username")
            or athlete.get("name")
            or f"{athlete.get('firstname', '')} {athlete.get('lastname', '')}".strip()
            or (str(ext_uid) if ext_uid else None)
        )
        return {
            "access_token": str(access_token),
            "refresh_token": str(refresh_token) if refresh_token else None,
            "expires_at": exp_iso,
            "external_user_id": str(ext_uid) if ext_uid is not None else None,
            "account_label": label or self.display_name,
            "scopes": str(data.get("scope") or self.default_scope),
        }

    def exchange_code(self, code: str, redirect_uri: str, state: Optional[str] = None) -> Dict[str, Any]:
        cid = self.get_client_id()
        csec = self.get_client_secret()
        if not cid or not csec:
            raise ValueError(f"{self.display_name} OAuth no configurado.")
        resp = requests.post(
            self.token_url,
            data={
                "client_id": cid,
                "client_secret": csec,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.display_name} token exchange error: HTTP {resp.status_code}")
        return self._parse_token_response(resp.json())

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        cid = self.get_client_id()
        csec = self.get_client_secret()
        if not cid or not csec:
            raise ValueError(f"{self.display_name} OAuth no configurado.")
        resp = requests.post(
            self.token_url,
            data={
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.display_name} token refresh error: HTTP {resp.status_code}")
        return self._parse_token_response(resp.json())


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

    def on_connected(self, user_id: str, access_token: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
        meta = dict(token_data.get("metadata") or {})
        meta["strava_terms"] = "single_athlete_isolated_no_ml_training"
        token_data["metadata"] = meta
        return token_data

    def revoke_token(self, access_token: str, external_user_id: Optional[str] = None) -> bool:
        if not access_token:
            return False
        resp = requests.post(
            "https://www.strava.com/oauth/deauthorize",
            data={"access_token": access_token},
            timeout=10,
        )
        return bool(resp.ok)

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        import strava_client
        after_ts: Optional[int] = None
        if since:
            try:
                raw_s = str(since).strip()
                if "T" in raw_s:
                    dt = datetime.fromisoformat(raw_s.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = datetime.fromisoformat(raw_s[:10]).replace(tzinfo=timezone.utc)
                after_ts = int(dt.timestamp())
            except Exception:
                after_ts = None

        max_items = max(1, int(limit))
        per_page = min(100, max_items)
        page = 1
        out: List[Dict[str, Any]] = []
        while len(out) < max_items:
            params: Dict[str, Any] = {"per_page": per_page, "page": page}
            if after_ts is not None:
                params["after"] = after_ts
            resp = requests.get(
                "https://www.strava.com/api/v3/athlete/activities",
                headers={"Authorization": f"Bearer {access_token}"},
                params=params,
                timeout=15,
            )
            if resp.status_code in (401, 403):
                raise PermissionError(f"Strava autorización caducada o revocada (HTTP {resp.status_code}).")
            if not resp.ok:
                raise RuntimeError(f"Strava API error: HTTP {resp.status_code}")
            batch = resp.json() or []
            if not isinstance(batch, list) or not batch:
                break
            for a in batch:
                if len(out) >= max_items:
                    break
                enc_poly = (a.get("map") or {}).get("summary_polyline") or ""
                poly = strava_client.decode_polyline(enc_poly) if enc_poly else []
                sid = str(a.get("id") or "")
                out.append({
                    "id": f"strava_{sid}",
                    "strava_id": sid,
                    "fecha": a.get("start_date_local") or a.get("start_date") or "",
                    "tipo": strava_client._map_strava_sport(a.get("sport_type") or a.get("type") or ""),
                    "nombre": a.get("name") or "Strava Activity",
                    "distancia_km": round(float(a.get("distance") or 0) / 1000.0, 2),
                    "duracion_min": round(float(a.get("moving_time") or a.get("elapsed_time") or 0) / 60.0, 1),
                    "elevacion_m": round(float(a.get("total_elevation_gain") or 0), 1),
                    "fc_media": int(a["average_heartrate"]) if a.get("average_heartrate") else None,
                    "fc_max": int(a["max_heartrate"]) if a.get("max_heartrate") else None,
                    "cadencia_media": int(a["average_cadence"]) if a.get("average_cadence") else None,
                    "potencia_media_w": float(a["average_watts"]) if a.get("average_watts") else None,
                    "polyline": poly,
                    "fuente": "Strava",
                    "source": "Strava",
                })
            if len(batch) < per_page:
                break
            page += 1
        return out

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if str(payload.get("object_type") or "").lower() != "activity":
            return None
        owner_id = payload.get("owner_id")
        if owner_id is None:
            return None
        return {
            "external_user_id": str(owner_id),
            "activity_id": str(payload.get("object_id") or ""),
            "aspect": str(payload.get("aspect_type") or "create"),
        }


class GarminOfficialProvider(_StandardOAuth2Provider):
    provider_id = "garmin"
    display_name = "Garmin Connect"
    auth_url = "https://connect.garmin.com/oauth2Confirm"
    token_url = "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    default_scope = "ACTIVITY_EXPORT TRAINING_WRITE"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    supports_wellness = True
    env_client_id_var = "GARMIN_CLIENT_ID"
    env_client_secret_var = "GARMIN_CLIENT_SECRET"

    def is_connectable(self) -> bool:
        return True

    def availability(self) -> str:
        return "ready"

    def get_authorize_url(self, user_id: str, redirect_uri: str, state: Optional[str] = None) -> str:
        cid = self.get_client_id()
        if not cid:
            raise ValueError(f"{self.display_name} OAuth no configurado ({self.env_client_id_var}).")
        st = state or create_oauth_state(user_id, self.provider_id)
        verifier = derive_oauth_pkce_verifier(st)
        challenge = compute_pkce_s256_challenge(verifier)
        params = {
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": st,
        }
        return f"{self.auth_url}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, state: Optional[str] = None) -> Dict[str, Any]:
        cid = self.get_client_id()
        csec = self.get_client_secret()
        if not cid or not csec:
            raise ValueError(f"{self.display_name} OAuth no configurado ({self.env_client_id_var}).")
        payload = {
            "grant_type": "authorization_code",
            "client_id": cid,
            "client_secret": csec,
            "code": code,
            "redirect_uri": redirect_uri,
        }
        if state:
            payload["code_verifier"] = derive_oauth_pkce_verifier(state)
        resp = requests.post(self.token_url, data=payload, timeout=15)
        if not resp.ok:
            raise RuntimeError(f"{self.display_name} token exchange error: HTTP {resp.status_code}")
        return self._parse_token_response(resp.json())

    def on_connected(self, user_id: str, access_token: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            id_resp = requests.get("https://apis.garmin.com/wellness-api/rest/user/id", headers=headers, timeout=10)
            if id_resp.ok:
                uid = (id_resp.json() or {}).get("userId")
                if uid:
                    token_data["external_user_id"] = str(uid)
                    if not token_data.get("account_label") or token_data.get("account_label") == self.display_name:
                        token_data["account_label"] = f"Garmin ({str(uid)[:8]})"
        except Exception:
            pass
        try:
            perm_resp = requests.get("https://apis.garmin.com/wellness-api/rest/user/permissions", headers=headers, timeout=10)
            if perm_resp.ok:
                perms = perm_resp.json()
                if isinstance(perms, list) and perms:
                    token_data["scopes"] = " ".join(str(p) for p in perms if p)
        except Exception:
            pass
        return token_data

    def revoke_token(self, access_token: str, external_user_id: Optional[str] = None) -> bool:
        try:
            resp = requests.delete(
                "https://apis.garmin.com/wellness-api/rest/user/registration",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            return resp.status_code in (200, 204)
        except Exception:
            return False

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        end_ts = int(datetime.now(timezone.utc).timestamp())
        start_ts = end_ts - 86400
        if since:
            try:
                parsed = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                cand = int(parsed.timestamp())
                # Garmin Health/Wellness pull endpoints limit query ranges to <= 24h
                start_ts = max(end_ts - 86400, min(cand, end_ts - 60))
            except Exception:
                pass
        resp = requests.get(
            "https://apis.garmin.com/wellness-api/rest/activities",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"uploadStartTimeInSeconds": start_ts, "uploadEndTimeInSeconds": end_ts},
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Garmin Wellness API error: HTTP {resp.status_code}")
        raw_items = resp.json() if resp.content else []
        if not isinstance(raw_items, list):
            raw_items = []
        out: List[Dict[str, Any]] = []
        for a in raw_items[:limit]:
            aid = a.get("activityId") or a.get("summaryId")
            st_sec = a.get("startTimeInSeconds")
            fecha_iso = (
                datetime.fromtimestamp(int(st_sec), tz=timezone.utc).isoformat()
                if st_sec is not None
                else ""
            )
            act_type = str(a.get("activityType") or "RUNNING").upper()
            tipo = "Ciclismo" if any(k in act_type for k in ("CYCL", "BIK")) else "Carrera"
            out.append({
                "id": f"garmin_{aid}",
                "fecha": fecha_iso,
                "tipo": tipo,
                "nombre": a.get("activityName") or f"Garmin {tipo}",
                "distancia_km": round(float(a.get("distanceInMeters") or 0) / 1000.0, 2),
                "duracion_min": round(float(a.get("durationInSeconds") or 0) / 60.0, 1),
                "elevacion_m": round(float(a.get("totalElevationGainInMeters") or 0), 1),
                "fc_media": int(a["averageHeartRateInBeatsPerMinute"]) if a.get("averageHeartRateInBeatsPerMinute") else None,
                "source": "Garmin Connect",
            })
        return out

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        items = payload.get("activities") or payload.get("activityDetails") or []
        if isinstance(items, list) and items:
            uid = items[0].get("userId")
            aid = items[0].get("activityId")
            if uid:
                return {"external_user_id": str(uid), "activity_id": str(aid or ""), "aspect": "create"}
        return None

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        import garmin_client
        if garmin_client.is_garmin_readonly():
            return {"status": "readonly_blocked", "message": "Modo solo lectura activo: escritura en Garmin bloqueada."}
        steps = _build_universal_workout_steps(workout)
        payload = {
            "workoutName": str(workout.get("titulo") or workout.get("nombre") or "AaronFit Session")[:80],
            "sport": _map_provider_sport(workout.get("tipo_sesion") or workout.get("tipo") or "Carrera"),
            "steps": steps,
        }
        resp = requests.post(
            "https://apis.garmin.com/training-api/workout/v2/workout",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Garmin Training API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return {"status": "sent", "provider": "garmin", "external_workout_id": str(data.get("workoutId") or "")}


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

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        end_d = datetime.now(timezone.utc).strftime("%Y%m%d")
        start_d = (since[:10].replace("-", "") if since else (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y%m%d"))
        resp = requests.get(
            "https://open.coros.com/v2/coros/sport/list",
            params={"token": access_token, "startDate": start_d, "endDate": end_d},
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"COROS API error: HTTP {resp.status_code}")
        items = (resp.json() or {}).get("data") or []
        out: List[Dict[str, Any]] = []
        for a in items[:limit]:
            sport_raw = str(a.get("mode") or a.get("sportType") or "").lower()
            tipo = "Ciclismo" if ("bike" in sport_raw or "cycl" in sport_raw) else ("Fuerza" if "strength" in sport_raw else "Carrera")
            start_ts = a.get("startTime")
            fecha = datetime.fromtimestamp(int(start_ts), tz=timezone.utc).isoformat() if start_ts else ""
            out.append({
                "id": f"coros_{a.get('labelId') or a.get('id')}",
                "fecha": fecha,
                "tipo": tipo,
                "nombre": a.get("name") or f"COROS {tipo}",
                "distancia_km": round(float(a.get("distance") or 0) / 1000.0, 2),
                "duracion_min": round(float(a.get("duration") or 0) / 60.0, 1),
                "elevacion_m": round(float(a.get("ascent") or 0), 1),
                "fc_media": int(a["avgHr"]) if a.get("avgHr") else None,
                "source": "COROS",
            })
        return out

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        items = payload.get("sportDataList") or []
        open_id = payload.get("openId") or (items[0].get("openId") if isinstance(items, list) and items else None)
        if not open_id:
            return None
        aid = items[0].get("labelId") if isinstance(items, list) and items else ""
        return {"external_user_id": str(open_id), "activity_id": str(aid or ""), "aspect": "create"}

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        steps = _build_universal_workout_steps(workout)
        payload = {
            "name": str(workout.get("titulo") or workout.get("nombre") or "AaronFit Session")[:80],
            "sportType": _map_provider_sport(workout.get("tipo_sesion") or workout.get("tipo") or "Carrera"),
            "planDate": str(workout.get("fecha") or datetime.now(timezone.utc).date().isoformat())[:10],
            "steps": steps,
        }
        resp = requests.post(
            "https://open.coros.com/v2/coros/workout/add",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"COROS Workout API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return {"status": "sent", "provider": "coros", "external_workout_id": str((data.get("data") or {}).get("id") or "")}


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

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        since_ms = 0
        if since:
            try:
                since_ms = int(datetime.fromisoformat(since[:10]).replace(tzinfo=timezone.utc).timestamp() * 1000)
            except Exception:
                since_ms = 0
        resp = requests.get(
            "https://cloudapi.suunto.com/v2/workouts",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"since": since_ms, "limit": min(100, max(1, int(limit)))},
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Suunto API error: HTTP {resp.status_code}")
        items = (resp.json() or {}).get("payload") or []
        out: List[Dict[str, Any]] = []
        for a in items[:limit]:
            act_id = str(a.get("workoutKey") or a.get("workoutId") or "")
            st_ms = a.get("startTime")
            fecha = datetime.fromtimestamp(int(st_ms) / 1000.0, tz=timezone.utc).isoformat() if st_ms else ""
            out.append({
                "id": f"suunto_{act_id}",
                "fecha": fecha,
                "tipo": "Ciclismo" if str(a.get("activityId")) in ("2", "10", "11") else "Carrera",
                "nombre": a.get("workoutName") or "Suunto Workout",
                "distancia_km": round(float(a.get("totalDistance") or 0) / 1000.0, 2),
                "duracion_min": round(float(a.get("totalTime") or 0) / 60.0, 1),
                "elevacion_m": round(float(a.get("totalAscent") or 0), 1),
                "fc_media": int((a.get("hrdata") or {}).get("avg")) if (a.get("hrdata") or {}).get("avg") else None,
                "source": "Suunto",
            })
        return out

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        steps = _build_universal_workout_steps(workout)
        payload = {
            "name": str(workout.get("titulo") or workout.get("nombre") or "AaronFit Session")[:80],
            "sport": _map_provider_sport(workout.get("tipo_sesion") or workout.get("tipo") or "Carrera"),
            "steps": steps,
        }
        resp = requests.post(
            "https://cloudapi.suunto.com/v2/workout",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Suunto Workout API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return {"status": "sent", "provider": "suunto", "external_workout_id": str(data.get("id") or "")}


class PolarOAuthProvider(_StandardOAuth2Provider):
    provider_id = "polar"
    display_name = "Polar Flow"
    auth_url = "https://flow.polar.com/oauth2/authorization"
    token_url = "https://polarremote.com/v2/oauth2/token"
    default_scope = "accesslink.read_all"
    supports_read = True
    supports_write = False
    supports_webhooks = True
    supports_wellness = True
    env_client_id_var = "POLAR_CLIENT_ID"
    env_client_secret_var = "POLAR_CLIENT_SECRET"

    def _basic_auth_header(self) -> str:
        cid = self.get_client_id()
        csec = self.get_client_secret()
        if not cid or not csec:
            raise ValueError(f"{self.display_name} OAuth no configurado ({self.env_client_id_var}).")
        raw = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
        return f"Basic {raw}"

    def exchange_code(self, code: str, redirect_uri: str, state: Optional[str] = None) -> Dict[str, Any]:
        resp = requests.post(
            self.token_url,
            headers={
                "Authorization": self._basic_auth_header(),
                "Accept": "application/json",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.display_name} token exchange error: HTTP {resp.status_code}")
        return self._parse_token_response(resp.json())

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        resp = requests.post(
            self.token_url,
            headers={
                "Authorization": self._basic_auth_header(),
                "Accept": "application/json",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.display_name} token refresh error: HTTP {resp.status_code}")
        return self._parse_token_response(resp.json())

    def on_connected(self, user_id: str, access_token: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
        # Step 1: Register athlete in Polar AccessLink (200/201 created, 409 already registered)
        reg_resp = requests.post(
            "https://www.polaraccesslink.com/v3/users",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={"member-id": f"aaronfit_{user_id}"},
            timeout=15,
        )
        if reg_resp.status_code not in (200, 201, 204, 409):
            raise RuntimeError(f"Polar AccessLink registro fallido: HTTP {reg_resp.status_code}")

        ext_uid = token_data.get("external_user_id")
        if reg_resp.ok and reg_resp.text:
            try:
                rj = reg_resp.json() or {}
                if rj.get("polar-user-id"):
                    ext_uid = str(rj["polar-user-id"])
                    token_data["external_user_id"] = ext_uid
            except Exception:
                pass
        if not ext_uid:
            raise RuntimeError("Polar AccessLink no devolvió identificador de usuario.")

        # Step 2: Verify read access before marking connection active
        ver_resp = requests.get(
            f"https://www.polaraccesslink.com/v3/users/{ext_uid}",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=15,
        )
        if not ver_resp.ok:
            raise RuntimeError(f"Polar AccessLink verificación fallida: HTTP {ver_resp.status_code}")
        try:
            vj = ver_resp.json() or {}
            full_name = f"{vj.get('first-name', '')} {vj.get('last-name', '')}".strip()
            if full_name:
                token_data["account_label"] = full_name
        except Exception:
            pass
        return token_data

    def revoke_token(self, access_token: str, external_user_id: Optional[str] = None) -> bool:
        if not access_token or not external_user_id:
            return False
        resp = requests.delete(
            f"https://www.polaraccesslink.com/v3/users/{external_user_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        return bool(resp.ok)

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        resp = requests.get(
            "https://www.polaraccesslink.com/v3/exercises",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Polar AccessLink autorización caducada o revocada (HTTP {resp.status_code}).")
        if not resp.ok:
            raise RuntimeError(f"Polar AccessLink API error: HTTP {resp.status_code}")
        items = resp.json() or []
        if not isinstance(items, list):
            items = items.get("exercises") or []
        since_prefix = str(since or "")[:10]
        out: List[Dict[str, Any]] = []
        for a in items:
            if len(out) >= limit:
                break
            fecha = str(a.get("start_time") or "")
            if since_prefix and fecha[:10] and fecha[:10] < since_prefix:
                continue
            sport_raw = str(a.get("sport") or a.get("detailed_sport_info") or "").lower()
            tipo = "Ciclismo" if ("cycl" in sport_raw or "bik" in sport_raw) else ("Fuerza" if "strength" in sport_raw else "Carrera")
            dur_sec = _parse_iso_duration_sec(str(a.get("duration") or ""))
            hr = a.get("heart_rate") or {}
            out.append({
                "id": f"polar_{a.get('id')}",
                "fecha": fecha,
                "tipo": tipo,
                "nombre": a.get("detailed_sport_info") or f"Polar {tipo}",
                "distancia_km": round(float(a.get("distance") or 0) / 1000.0, 2),
                "duracion_min": round(dur_sec / 60.0, 1),
                "elevacion_m": round(float(a.get("ascent") or 0), 1),
                "fc_media": int(hr["average"]) if hr.get("average") else None,
                "fc_max": int(hr["maximum"]) if hr.get("maximum") else None,
                "calorias": int(a["calories"]) if a.get("calories") else None,
                "fuente": "Polar",
                "source": "Polar",
            })
        return out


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

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        resp = requests.get(
            "https://api.wahooligan.com/v1/workouts",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"per_page": min(100, max(1, int(limit))), "page": 1},
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Wahoo API error: HTTP {resp.status_code}")
        items = (resp.json() or {}).get("workouts") or []
        out: List[Dict[str, Any]] = []
        for a in items[:limit]:
            summary = a.get("workout_summary") or {}
            wt_raw = a.get("workout_type_id")
            wt_id = str(wt_raw) if wt_raw is not None else ""
            tipo = "Ciclismo" if wt_id in ("0", "12", "13") else "Carrera"
            out.append({
                "id": f"wahoo_{a.get('id')}",
                "fecha": a.get("starts") or "",
                "tipo": tipo,
                "nombre": a.get("name") or f"Wahoo {tipo}",
                "distancia_km": round(float(summary.get("distance_accum") or 0) / 1000.0, 2),
                "duracion_min": round(float(summary.get("duration_active_accum") or a.get("minutes") or 0) / 60.0, 1),
                "elevacion_m": round(float(summary.get("ascent_accum") or 0), 1),
                "fc_media": int(summary["heart_rate_avg"]) if summary.get("heart_rate_avg") else None,
                "potencia_media_w": float(summary["power_avg"]) if summary.get("power_avg") else None,
                "source": "Wahoo",
            })
        return out

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        user_obj = payload.get("user") or {}
        uid = user_obj.get("id") or payload.get("user_id")
        if not uid:
            return None
        ws = payload.get("workout_summary") or {}
        return {"external_user_id": str(uid), "activity_id": str(ws.get("id") or ""), "aspect": "create"}

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        steps = _build_universal_workout_steps(workout)
        payload = {
            "name": str(workout.get("titulo") or workout.get("nombre") or "AaronFit Session")[:80],
            "sport": _map_provider_sport(workout.get("tipo_sesion") or workout.get("tipo") or "Carrera"),
            "steps": steps,
        }
        resp = requests.post(
            "https://api.wahooligan.com/v1/workouts",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Wahoo Workout API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return {"status": "sent", "provider": "wahoo", "external_workout_id": str(data.get("id") or "")}


class IntervalsIcuOAuthProvider(_StandardOAuth2Provider):
    provider_id = "intervals_icu"
    display_name = "Intervals.icu"
    auth_url = "https://intervals.icu/oauth/authorize"
    token_url = "https://intervals.icu/api/oauth/token"
    default_scope = "ACTIVITY:READ,WELLNESS:READ"
    supports_read = True
    supports_write = True
    supports_webhooks = True
    supports_wellness = True
    env_client_id_var = "INTERVALS_ICU_CLIENT_ID"
    env_client_secret_var = "INTERVALS_ICU_CLIENT_SECRET"

    def is_connectable(self) -> bool:
        return True

    def availability(self) -> str:
        return "ready"

    def _auth_headers(self, access_token: str) -> Dict[str, str]:
        tok = str(access_token or "").strip()
        if tok.startswith("apikey:"):
            raw_key = tok[len("apikey:"):].strip()
            b64 = base64.b64encode(f"API_KEY:{raw_key}".encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {b64}"}
        return {"Authorization": f"Bearer {tok}"}

    def on_connected(self, user_id: str, access_token: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
        resp = requests.get(
            "https://intervals.icu/api/v1/athlete/0",
            headers=self._auth_headers(access_token),
            timeout=15,
        )
        if resp.status_code in (401, 403) or not resp.ok:
            raise ValueError(
                f"Intervals.icu rechazó la clave (HTTP {resp.status_code}). Revisa tu API Key en Settings → Developer Settings."
            )
        data = resp.json() or {}
        if data.get("id"):
            token_data["external_user_id"] = str(data["id"])
        if data.get("name") or data.get("email") or data.get("id"):
            token_data["account_label"] = str(data.get("name") or data.get("email") or data.get("id"))
        if str(access_token or "").strip().startswith("apikey:"):
            token_data["scopes"] = "ACTIVITY:READ WELLNESS:READ CALENDAR:WRITE"
        return token_data

    def fetch_activities(self, access_token: str, since: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if since:
            params["oldest"] = str(since)[:10]
        resp = requests.get(
            "https://intervals.icu/api/v1/athlete/0/activities",
            headers=self._auth_headers(access_token),
            params=params,
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Intervals.icu autorización caducada o revocada (HTTP {resp.status_code}).")
        if not resp.ok:
            raise RuntimeError(f"Intervals.icu API error: HTTP {resp.status_code}")
        items = resp.json() or []
        out: List[Dict[str, Any]] = []
        for a in items[:limit]:
            raw_type = str(a.get("type") or "").lower()
            tipo = (
                "Ciclismo"
                if ("ride" in raw_type or "cycl" in raw_type)
                else ("Fuerza" if ("weight" in raw_type or "strength" in raw_type) else "Carrera")
            )
            dist_km = round(float(a.get("distance") or 0) / 1000.0, 2)
            has_gps_hint = bool(
                a.get("start_latlng")
                or a.get("has_gps")
                or ("latlng" in (a.get("stream_types") or []))
            )
            out.append({
                "id": f"intervals_{a.get('id')}",
                "_raw_intervals_id": str(a.get("id") or ""),
                "_has_gps_candidate": bool(has_gps_hint and dist_km > 0.2 and tipo != "Fuerza" and not a.get("trainer")),
                "fecha": a.get("start_date_local") or a.get("start_date") or "",
                "tipo": tipo,
                "nombre": a.get("name") or f"Intervals.icu {tipo}",
                "distancia_km": dist_km,
                "duracion_min": round(float(a.get("moving_time") or a.get("elapsed_time") or 0) / 60.0, 1),
                "elevacion_m": round(float(a.get("total_elevation_gain") or 0), 1),
                "fc_media": int(a["average_hr"]) if a.get("average_hr") else None,
                "fc_max": int(a["max_hr"]) if a.get("max_hr") else None,
                "potencia_media_w": float(a["icu_average_watts"]) if a.get("icu_average_watts") else None,
                "calorias": int(a["calories"]) if a.get("calories") else None,
                "fuente": "Intervals.icu",
                "source": "Intervals.icu",
            })

        # Enrich up to 5 most recent GPS activities with route polylines in parallel
        gps_targets = [item for item in out if item.get("_has_gps_candidate") and item.get("_raw_intervals_id")][:5]
        if gps_targets:
            from concurrent.futures import ThreadPoolExecutor
            def _load_poly(item: Dict[str, Any]) -> None:
                try:
                    poly = self.fetch_activity_polyline(access_token, item["_raw_intervals_id"])
                    if len(poly) >= 2:
                        item["polyline"] = poly
                except Exception:
                    pass
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(_load_poly, gps_targets))

        for item in out:
            item.pop("_raw_intervals_id", None)
            item.pop("_has_gps_candidate", None)
        return out

    @staticmethod
    def _clean_latlng_points(raw_pts: Any, max_points: int = 350) -> List[List[float]]:
        if not isinstance(raw_pts, list):
            return []
        cleaned: List[List[float]] = []
        for pt in raw_pts:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[0] is not None and pt[1] is not None:
                try:
                    lat = float(pt[0])
                    lon = float(pt[1])
                    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0 and (abs(lat) > 0.001 or abs(lon) > 0.001):
                        cleaned.append([round(lat, 6), round(lon, 6)])
                except (TypeError, ValueError):
                    continue
        if len(cleaned) > max_points:
            step = max(1, len(cleaned) // max_points)
            sampled = cleaned[::step]
            if sampled[-1] != cleaned[-1]:
                sampled.append(cleaned[-1])
            return sampled
        return cleaned

    def fetch_activity_polyline(self, access_token: str, raw_activity_id: str) -> List[List[float]]:
        aid = str(raw_activity_id or "").strip()
        if not aid:
            return []
        headers = self._auth_headers(access_token)
        # 1) Lightweight /map endpoint
        try:
            r_map = requests.get(
                f"https://intervals.icu/api/v1/athlete/0/activities/{aid}/map",
                headers=headers,
                timeout=8,
            )
            if r_map.status_code == 200 and r_map.text:
                m_json = r_map.json() or {}
                pts = self._clean_latlng_points(m_json.get("latlngs") or m_json.get("latlng"))
                if len(pts) >= 2:
                    return pts
        except Exception:
            pass
        # 2) Fallback /streams?types=latlng
        try:
            r_str = requests.get(
                f"https://intervals.icu/api/v1/athlete/0/activities/{aid}/streams",
                headers=headers,
                params={"types": "latlng"},
                timeout=8,
            )
            if r_str.status_code == 200 and r_str.text:
                s_json = r_str.json()
                raw_latlng = None
                if isinstance(s_json, dict):
                    raw_latlng = s_json.get("latlng") or s_json.get("latlngs")
                elif isinstance(s_json, list):
                    for stream_item in s_json:
                        if isinstance(stream_item, dict) and stream_item.get("type") == "latlng":
                            raw_latlng = stream_item.get("data")
                            break
                pts = self._clean_latlng_points(raw_latlng)
                if len(pts) >= 2:
                    return pts
        except Exception:
            pass
        return []

    def fetch_wellness(self, access_token: str, oldest: Optional[str] = None, newest: Optional[str] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if oldest:
            params["oldest"] = str(oldest)[:10]
        if newest:
            params["newest"] = str(newest)[:10]
        resp = requests.get(
            "https://intervals.icu/api/v1/athlete/0/wellness",
            headers=self._auth_headers(access_token),
            params=params,
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Intervals.icu Wellness autorización caducada (HTTP {resp.status_code}).")
        if not resp.ok:
            raise RuntimeError(f"Intervals.icu Wellness API error: HTTP {resp.status_code}")
        return resp.json() or []

    @staticmethod
    def _format_step_duration(seconds: int) -> str:
        total_sec = max(15, int(round(seconds)))
        mins = total_sec // 60
        secs = total_sec % 60
        if secs == 0:
            return f"{mins}m"
        if mins > 0:
            return f"{mins}m{secs}s"
        return f"{secs}s"

    def _build_intervals_event_payload(self, workout: Dict[str, Any]) -> Dict[str, Any]:
        sport_raw = str(workout.get("tipo_sesion") or workout.get("tipo") or "Carrera").strip().lower()
        if "bici" in sport_raw or "cicl" in sport_raw or "cycl" in sport_raw or "ride" in sport_raw:
            ev_type = "Ride"
        elif "fuerza" in sport_raw or "strength" in sport_raw:
            ev_type = "WeightTraining"
        else:
            ev_type = "Run"

        import plan_config

        day_str = str(workout.get("fecha") or datetime.now(timezone.utc).date().isoformat())[:10]
        title = str(workout.get("titulo") or workout.get("nombre") or f"AaronFit {ev_type}")[:100]
        raw_id = str(workout.get("local_session_id") or workout.get("id") or "")
        franja = str(workout.get("franja") or "s1")
        external_id, _ = plan_config.normalize_weekly_session_id(raw_id, day_str, franja)

        desc_lines: List[str] = []
        if ev_type == "WeightTraining":
            ejercicios = workout.get("ejercicios") or []
            if isinstance(ejercicios, list) and ejercicios:
                desc_lines.append("Rutina de Fuerza AaronFit:")
                for ex in ejercicios:
                    if not isinstance(ex, dict):
                        continue
                    ex_name = str(ex.get("nombre") or "Ejercicio").strip()
                    series = ex.get("series") or 3
                    reps = ex.get("repeticiones") or 12
                    desc_lines.append(f"• {ex_name}: {series}x{reps}")
                desc_lines.append("")
            dur_min = max(15, int(round(float(workout.get("duracion_min") or workout.get("duracion_estimada_min") or 30.0))))
            desc_lines.append("Main Set")
            desc_lines.append(f"- {dur_min}m 55-70% HR")
        else:
            phases = workout.get("phases") or workout.get("bloques") or []
            valid_phases = [p for p in phases if isinstance(p, dict)] if isinstance(phases, list) else []
            if valid_phases:
                # Never mix pace/power targets with HR targets in the same workout (Garmin limitation)
                pace_matches = []
                watt_matches = []
                for p in valid_phases:
                    tp = str(p.get("target_pace") or p.get("objetivo") or "")
                    pace_matches.append(re.search(r"(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})", tp))
                    watt_matches.append(re.search(r"(\d+)\s*[-–]\s*(\d+)\s*W", tp, re.IGNORECASE))

                use_pace = ev_type == "Run" and all(m is not None for m in pace_matches)
                use_power = ev_type == "Ride" and all(m is not None for m in watt_matches)

                warmup_lines: List[str] = []
                main_lines: List[str] = []
                cooldown_lines: List[str] = []

                for idx, p in enumerate(valid_phases):
                    raw_name = str(p.get("name") or p.get("titulo") or p.get("nombre") or f"Bloque {idx + 1}")
                    clean_name = re.sub(r"\s+", " ", raw_name.replace("-", " ").replace("–", " ")).strip()
                    sec_val = float(p.get("duration_seconds") or 0)
                    if sec_val <= 0:
                        sec_val = float(p.get("duracion_min") or p.get("duration_min") or 10) * 60.0
                    dur_str = self._format_step_duration(int(round(sec_val)))
                    ptype = str(p.get("type") or p.get("tipo") or "WORK").strip().upper()
                    zone_raw = str(p.get("zone") or p.get("zona") or "").lower()

                    if use_pace and pace_matches[idx] is not None:
                        m = pace_matches[idx]
                        target_str = f"{m.group(1)}-{m.group(2)}/km Pace"
                    elif use_power and watt_matches[idx] is not None:
                        m = watt_matches[idx]
                        target_str = f"{m.group(1)}-{m.group(2)}W"
                    else:
                        is_intense = any(
                            k in clean_name.lower() or k in zone_raw
                            for k in ("interval", "rapid", "rápid", "tempo", "fartlek", "serie", "cuesta", "umbral", "z4", "z5")
                        )
                        if ptype == "WARMUP":
                            target_str = "55-68% HR" if ev_type == "Run" else "55-65% HR"
                        elif ptype in ("COOLDOWN", "REST", "RECOVERY"):
                            target_str = "50-62% HR" if ev_type == "Run" else "50-60% HR"
                        elif is_intense:
                            target_str = "80-88% HR"
                        else:
                            target_str = "68-78% HR"

                    line = f"- {clean_name} {dur_str} {target_str}".strip()
                    if ptype == "WARMUP":
                        warmup_lines.append(line)
                    elif ptype == "COOLDOWN":
                        cooldown_lines.append(line)
                    else:
                        main_lines.append(line)

                if warmup_lines:
                    desc_lines.append("Warmup")
                    desc_lines.extend(warmup_lines)
                    desc_lines.append("")
                if main_lines:
                    desc_lines.append("Main Set")
                    desc_lines.extend(main_lines)
                    desc_lines.append("")
                if cooldown_lines:
                    desc_lines.append("Cooldown")
                    desc_lines.extend(cooldown_lines)
            else:
                dur_min = max(15, int(round(float(workout.get("duracion_min") or workout.get("duracion_estimada_min") or 40.0))))
                desc_lines.append("Main Set")
                desc_lines.append(f"- {dur_min}m 68-78% HR")

        return {
            "category": "WORKOUT",
            "type": ev_type,
            "name": title,
            "start_date_local": f"{day_str}T08:00:00",
            "description": "\n".join(desc_lines).strip(),
            "external_id": external_id,
        }

    def push_workouts_bulk(self, access_token: str, workouts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        payloads = [self._build_intervals_event_payload(w) for w in workouts]
        resp = requests.post(
            "https://intervals.icu/api/v1/athlete/0/events/bulk?upsert=true",
            headers={**self._auth_headers(access_token), "Content-Type": "application/json"},
            json=payloads,
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Intervals.icu autorización inválida o revocada (HTTP {resp.status_code}).")
        if not resp.ok:
            raise RuntimeError(f"Intervals.icu Calendar API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else []
        return data if isinstance(data, list) else []

    def fetch_events(self, access_token: str, oldest: str, newest: str) -> List[Dict[str, Any]]:
        resp = requests.get(
            "https://intervals.icu/api/v1/athlete/0/events",
            headers=self._auth_headers(access_token),
            params={"oldest": str(oldest)[:10], "newest": str(newest)[:10]},
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Intervals.icu autorización inválida o revocada (HTTP {resp.status_code}).")
        if not resp.ok:
            raise RuntimeError(f"Intervals.icu Calendar API error: HTTP {resp.status_code}")
        data = resp.json() if resp.content else []
        return data if isinstance(data, list) else []

    def delete_event(self, access_token: str, event_id: Any) -> bool:
        clean_id = str(event_id or "").strip()
        if not clean_id:
            return False
        resp = requests.delete(
            f"https://intervals.icu/api/v1/athlete/0/events/{clean_id}",
            headers=self._auth_headers(access_token),
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise PermissionError(f"Intervals.icu autorización inválida o revocada (HTTP {resp.status_code}).")
        if resp.status_code == 404:
            return True
        if not resp.ok:
            raise RuntimeError(f"Intervals.icu delete event error: HTTP {resp.status_code}")
        return True

    def push_workout(self, access_token: str, workout: Dict[str, Any]) -> Dict[str, Any]:
        created = self.push_workouts_bulk(access_token, [workout])
        ev = created[0] if created and isinstance(created[0], dict) else {}
        day_str = str(workout.get("fecha") or datetime.now(timezone.utc).date().isoformat())[:10]
        ev_id = str(ev.get("id") or workout.get("local_session_id") or "")
        return {
            "status": "sent",
            "provider": "intervals_icu",
            "method": "intervals_icu_bridge",
            "workout_id": ev_id,
            "schedule_id": ev_id,
            "external_workout_id": ev_id,
            "scheduled_date": day_str,
            "upload_status": "uploaded",
            "schedule_status": "scheduled",
            "message": f"¡Entrenamiento programado vía Intervals.icu ({day_str}) → sincronizado con tu reloj Garmin!",
        }


class AppleHealthCatalogProvider(DeviceProvider):
    provider_id = "apple_health"
    display_name = "Apple Health"
    default_scope = "healthkit:read"
    supports_read = True
    supports_write = False
    supports_webhooks = False
    supports_wellness = True

    def is_configured(self) -> bool:
        return False

    def is_connectable(self) -> bool:
        return False

    def availability(self) -> str:
        return "future"

    def exchange_code(self, code: str, redirect_uri: str, state: Optional[str] = None) -> Dict[str, Any]:
        raise ValueError("Apple Health estará disponible próximamente mediante app iOS y HealthKit.")

    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        raise ValueError("Apple Health estará disponible próximamente mediante app iOS y HealthKit.")


_VALID_CONNECTION_STATES = {
    "disconnected",
    "pending_authorization",
    "connecting",
    "connected",
    "syncing",
    "error",
    "revoked",
}


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: Dict[str, DeviceProvider] = {
            p.provider_id: p
            for p in (
                GarminOfficialProvider(),
                StravaOAuthProvider(),
                IntervalsIcuOAuthProvider(),
                PolarOAuthProvider(),
                CorosOAuthProvider(),
                SuuntoOAuthProvider(),
                AppleHealthCatalogProvider(),
                WahooOAuthProvider(),
            )
        }

    def get(self, provider_id: str) -> Optional[DeviceProvider]:
        return self._providers.get(str(provider_id or "").strip().lower())

    def list_providers(self) -> List[Dict[str, Any]]:
        return [p.describe() for p in self._providers.values()]

    def get_user_provider_matrix(self, user_id: str) -> List[Dict[str, Any]]:
        import database

        uid = str(user_id or "aaron").strip() or "aaron"
        garmin_user_connected = False
        garmin_readonly = False
        garmin_cooldown_sec = 0
        try:
            import garmin_client
            garmin_client.ensure_garmin_user_migrated(uid)
            garmin_user_connected = bool(garmin_client.is_garmin_connected(user_id=uid))
            garmin_readonly = bool(garmin_client.is_garmin_readonly())
            budget = garmin_client.check_garmin_sync_budget(user_id=uid, manual=True, force=False)
            if not budget.get("allowed"):
                garmin_cooldown_sec = int(budget.get("retry_after_sec") or 0)
        except Exception:
            garmin_user_connected = False

        conns = {c["provider"]: c for c in database.get_device_connections(user_id=uid)}

        matrix: List[Dict[str, Any]] = []
        for pid, prov in self._providers.items():
            row = conns.get(pid)
            info = prov.describe()
            raw_status = str(row.get("status") or "").strip().lower() if row else "disconnected"
            if raw_status not in _VALID_CONNECTION_STATES:
                raw_status = "disconnected"

            is_conn = (raw_status == "connected") or (pid == "garmin" and garmin_user_connected and raw_status != "disconnected")
            if pid == "garmin" and is_conn:
                status = "error" if raw_status == "error" and garmin_cooldown_sec > 0 else "connected"
            elif info["availability"] == "future":
                is_conn = False
                status = "future"
            else:
                status = "connected" if is_conn else raw_status

            scopes = row.get("scopes") if row else None
            account_label = row.get("account_label") if row else None
            cooldown_sec = 0
            if pid == "garmin":
                if garmin_readonly:
                    info["supports_write"] = False
                if is_conn and not scopes:
                    scopes = "Lectura Garmin (Solo lectura)" if garmin_readonly else "Lectura y envío Garmin"
                if is_conn and not account_label and uid == "aaron":
                    account_label = "Aarón"
                cooldown_sec = garmin_cooldown_sec

            info.update({
                "connected": is_conn,
                "status": status,
                "auth_type": row.get("auth_type") if row else ("garmin_session" if (pid == "garmin" and garmin_user_connected) else None),
                "account_label": account_label,
                "scopes": scopes,
                "expires_at": row.get("expires_at") if row else None,
                "last_sync_at": row.get("last_sync_at") if row else None,
                "last_error": _sanitize_provider_error(row.get("last_error") if row else None),
                "cooldown_remaining_sec": cooldown_sec,
            })
            matrix.append(info)
        return matrix


REGISTRY = ProviderRegistry()


def ensure_valid_access_token(user_id: str, provider_id: str) -> str:
    """Returns a valid decrypted OAuth2 access_token, refreshing and persisting if expired."""
    import database

    prov = REGISTRY.get(provider_id)
    if not prov:
        raise ValueError(f"Proveedor no soportado: {provider_id}")
    row = database.get_device_connection_oauth(user_id, prov.provider_id)
    if not row or row.get("status") != "connected":
        raise ValueError(f"{prov.display_name} no está conectado para {user_id}.")

    access_token = decrypt_oauth_token(row.get("access_token_enc"))
    if not access_token:
        raise ValueError(f"Token de acceso ausente o inválido para {prov.display_name}.")

    if access_token.startswith("apikey:") or str(row.get("auth_type") or "").strip().lower() == "api_key":
        return access_token

    if token_needs_refresh(row.get("expires_at")):
        refresh_tok = decrypt_oauth_token(row.get("refresh_token_enc"))
        if not refresh_tok:
            database.upsert_device_connection_oauth(
                user_id,
                prov.provider_id,
                status="revoked",
                last_error="Sesión caducada sin token de renovación; vuelve a conectar.",
            )
            raise PermissionError(f"{prov.display_name}: sesión caducada; vuelve a conectar.")
        try:
            refreshed = prov.refresh_access_token(refresh_tok)
        except Exception as ref_err:
            err_msg = str(ref_err)
            if any(code in err_msg for code in ("400", "401", "403")):
                database.upsert_device_connection_oauth(
                    user_id,
                    prov.provider_id,
                    status="revoked",
                    last_error="Sesión caducada o revocada; vuelve a conectar.",
                )
                raise PermissionError(f"{prov.display_name}: autorización revocada o caducada.") from ref_err
            raise
        access_token = refreshed["access_token"]
        database.upsert_device_connection_oauth(
            user_id,
            prov.provider_id,
            status="connected",
            access_token_enc=encrypt_oauth_token(access_token),
            refresh_token_enc=encrypt_oauth_token(refreshed.get("refresh_token") or refresh_tok),
            expires_at=refreshed.get("expires_at"),
            external_user_id=refreshed.get("external_user_id") or row.get("external_user_id"),
            scopes=refreshed.get("scopes") or row.get("scopes"),
        )
    return access_token


def sync_provider_activities(user_id: str, provider_id: str, since: Optional[str] = None, limit: int = 30) -> Dict[str, Any]:
    """Fetches activities from an OAuth2 provider, deduplicates cross-provider, and persists for user_id."""
    import database

    prov = REGISTRY.get(provider_id)
    if not prov:
        raise ValueError(f"Proveedor no soportado: {provider_id}")
    uid = str(user_id or "aaron").strip() or "aaron"
    try:
        token = ensure_valid_access_token(uid, prov.provider_id)
        conn_row = database.get_device_connection_oauth(uid, prov.provider_id)
        effective_since = since
        if effective_since is None and conn_row and conn_row.get("last_sync_at"):
            effective_since = str(conn_row["last_sync_at"])[:10]

        database.upsert_device_connection_oauth(uid, prov.provider_id, status="syncing", last_error=None)
        acts = prov.fetch_activities(token, since=effective_since, limit=limit)
        unique_acts: List[Dict[str, Any]] = []
        dedup_skipped = 0
        for a in acts:
            a["user_id"] = uid
            a.setdefault("fuente", a.get("source") or prov.display_name)
            dup = database.find_duplicate_activity_for_user(
                uid,
                a.get("fecha") or "",
                float(a.get("distancia_km") or 0.0),
                float(a.get("duracion_min") or 0.0),
                a.get("tipo") or "",
                exclude_external_id=a.get("id"),
            )
            if dup:
                dedup_skipped += 1
            else:
                unique_acts.append(a)
        if unique_acts:
            database.upsert_activities(unique_acts, user_id=uid)

        meta: Dict[str, Any] = {}
        if conn_row and conn_row.get("metadata_json"):
            try:
                parsed_m = json.loads(conn_row["metadata_json"])
                if isinstance(parsed_m, dict):
                    meta = parsed_m
            except Exception:
                meta = {}

        wellness_count = 0
        if hasattr(prov, "fetch_wellness") and callable(getattr(prov, "fetch_wellness")):
            try:
                oldest_w = (datetime.now(timezone.utc) - timedelta(days=7)).date().isoformat()
                newest_w = datetime.now(timezone.utc).date().isoformat()
                w_rows = prov.fetch_wellness(token, oldest=oldest_w, newest=newest_w)
                if isinstance(w_rows, list) and w_rows:
                    wellness_count = len(w_rows)
                    meta["latest_wellness"] = w_rows[-1]
            except Exception:
                pass

        now_iso = datetime.now(timezone.utc).isoformat()
        database.upsert_device_connection_oauth(
            uid,
            prov.provider_id,
            status="connected",
            last_sync_at=now_iso,
            metadata=meta or None,
            last_error=None,
        )
        return {
            "status": "ok",
            "provider": prov.provider_id,
            "user_id": uid,
            "fetched": len(unique_acts),
            "dedup_skipped": dedup_skipped,
            "wellness_days": wellness_count,
            "last_sync_at": now_iso,
        }
    except PermissionError as auth_exc:
        try:
            database.upsert_device_connection_oauth(
                uid,
                prov.provider_id,
                status="revoked",
                last_error=_sanitize_provider_error(str(auth_exc)),
            )
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            database.upsert_device_connection_oauth(
                uid,
                prov.provider_id,
                status="error",
                last_error=_sanitize_provider_error(str(exc)),
            )
        except Exception:
            pass
        raise


def handle_provider_webhook(provider_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parses a push webhook from a device provider and triggers idempotent sync for the matched user."""
    import database

    prov = REGISTRY.get(provider_id)
    if not prov:
        raise ValueError(f"Proveedor no soportado: {provider_id}")
    event = prov.parse_webhook_event(payload or {})
    if not event:
        return {"status": "ignored", "provider": prov.provider_id, "reason": "non_activity_event"}

    user_id = database.find_user_by_external_provider_id(prov.provider_id, event["external_user_id"])
    if not user_id:
        return {"status": "ignored", "provider": prov.provider_id, "reason": "unknown_external_user"}

    sync_res = sync_provider_activities(user_id, prov.provider_id, limit=10)
    return {"status": "processed", "event": event, "sync": sync_res}


def _map_provider_sport(tipo: str) -> str:
    s = str(tipo or "").strip().lower()
    if "bici" in s or "cycl" in s or "ride" in s:
        return "CYCLING"
    if "fuerza" in s or "strength" in s:
        return "STRENGTH"
    return "RUNNING"


def _build_universal_workout_steps(workout: Dict[str, Any]) -> List[Dict[str, Any]]:
    phases = workout.get("phases") or workout.get("bloques") or []
    steps: List[Dict[str, Any]] = []
    if isinstance(phases, list) and phases:
        for idx, ph in enumerate(phases):
            if not isinstance(ph, dict):
                continue
            dur_min = float(ph.get("duracion_min") or ph.get("duration_min") or 0.0)
            steps.append({
                "order": idx + 1,
                "step_type": str(ph.get("tipo") or ph.get("fase") or "interval").lower(),
                "name": str(ph.get("titulo") or ph.get("nombre") or f"Bloque {idx + 1}"),
                "duration_sec": max(60, int(round(dur_min * 60.0))) if dur_min > 0 else 600,
                "target_zone": str(ph.get("zona") or ph.get("objetivo") or ""),
            })
    if not steps:
        total_min = float(workout.get("duracion_min") or workout.get("duracion_estimada_min") or 40.0)
        steps.append({
            "order": 1,
            "step_type": "active",
            "name": str(workout.get("titulo") or workout.get("nombre") or "Sesión Principal"),
            "duration_sec": max(300, int(round(total_min * 60.0))),
            "target_zone": str(workout.get("zona_objetivo") or ""),
        })
    return steps


def has_intervals_write_bridge(user_id: str) -> bool:
    """True when the authenticated user has a connected Intervals.icu account (API Key or OAuth)."""
    import database
    uid = str(user_id or "aaron").strip() or "aaron"
    row = database.get_device_connection_oauth(uid, "intervals_icu")
    return bool(row and row.get("status") == "connected" and row.get("access_token_enc"))


def _merge_local_legacy_candidates(
    remote_candidates: List[Dict[str, Any]],
    dias: List[Dict[str, Any]],
    today_str: str,
) -> List[Dict[str, Any]]:
    """Añade candidatos de bloqueo local (garmin_workout_sync) que no tengan evento remoto en Intervals."""
    import database
    import plan_config

    out = list(remote_candidates or [])
    future_dates = sorted({
        str(d.get("fecha") or "")[:10]
        for d in (dias or [])
        if isinstance(d, dict) and d.get("fecha") and str(d.get("fecha"))[:10] >= today_str and not d.get("completado")
    })
    if not future_dates:
        return out
    day_by_date = {str(d.get("fecha") or "")[:10]: d for d in (dias or []) if isinstance(d, dict) and d.get("fecha")}
    seen_ext = {str(c.get("external_id") or "").strip() for c in out}
    for r in database.find_legacy_garmin_sync_rows_for_dates(future_dates):
        sid = str(r.get("local_session_id") or "").strip()
        d_str = str(r.get("scheduled_date") or "")[:10]
        if not sid or not d_str or sid in seen_ext or not plan_config.is_legacy_weekly_session_id(sid):
            continue
        day_info = day_by_date.get(d_str) or {}
        if day_info.get("completado"):
            continue
        seen_ext.add(sid)
        out.append({
            "provider": "local_garmin_sync",
            "event_id": sid,
            "external_id": sid,
            "fecha": d_str,
            "name": str(day_info.get("titulo") or sid),
            "reason": "legacy_local_sync_cleanup",
            "local_only": True,
        })
    return out


def preview_intervals_cleanup(user_id: str, plan: Dict[str, Any]) -> Dict[str, Any]:
    """Dry-run read-only: lista los eventos futuros de Intervals.icu y bloqueos legacy locales que se limpiarían."""
    import plan_config
    uid = str(user_id or "aaron").strip() or "aaron"
    dias = [d for d in (plan.get("dias") or []) if isinstance(d, dict)]
    today_str = datetime.now(timezone.utc).date().isoformat()
    all_dates = sorted({str(d.get("fecha") or "")[:10] for d in dias if d.get("fecha")})
    if not all_dates:
        return {"dry_run": True, "provider": "intervals_icu", "candidates": [], "count": 0}
    prov = REGISTRY.get("intervals_icu")
    if not isinstance(prov, IntervalsIcuOAuthProvider):
        raise ValueError("Proveedor Intervals.icu no disponible")
    token = ensure_valid_access_token(uid, "intervals_icu")
    remote_events = prov.fetch_events(token, min(all_dates), max(all_dates))
    candidates = plan_config.classify_remote_intervals_cleanup(remote_events, dias, today_str)
    candidates = _merge_local_legacy_candidates(candidates, dias, today_str)
    return {
        "dry_run": True,
        "provider": "intervals_icu",
        "candidates": candidates,
        "count": len(candidates),
    }


def sync_weekly_plan_via_intervals(
    user_id: str,
    plan: Dict[str, Any],
    delete_obsolete: bool = False,
) -> Dict[str, Any]:
    """Idempotently pushes all pending non-rest days of plan via Intervals.icu bulk upsert.
    When delete_obsolete=False (default), runs remote deletion in dry-run simulation mode.
    """
    import database
    uid = str(user_id or "aaron").strip() or "aaron"
    summary: Dict[str, Any] = {
        "checked_count": 0,
        "already_exists_count": 0,
        "uploaded_count": 0,
        "updated_count": 0,
        "already_scheduled_count": 0,
        "scheduled_new_count": 0,
        "needs_review_count": 0,
        "migration_blocked_count": 0,
        "migration_blocked_dates": [],
        "delete_dry_run": not bool(delete_obsolete),
        "obsolete_delete_candidates": [],
        "deleted_count": 0,
        "deleted_events": [],
        "local_migrated_count": 0,
        "local_migrated_events": [],
        "errors_count": 0,
        "errors": [],
        "sessions": [],
    }
    dias = plan.get("dias") or []
    pending_days = [
        d for d in dias
        if isinstance(d, dict) and d.get("tipo") != "Descanso" and not d.get("cancelado") and not d.get("completado")
    ]
    plan["garmin_readonly"] = False
    plan["garmin_write_ready"] = True

    prov = REGISTRY.get("intervals_icu")
    if not isinstance(prov, IntervalsIcuOAuthProvider):
        raise ValueError("Proveedor Intervals.icu no disponible")
    token = ensure_valid_access_token(uid, "intervals_icu")

    import plan_config

    all_dates = sorted({str(d.get("fecha") or "")[:10] for d in dias if isinstance(d, dict) and d.get("fecha")})
    dates = sorted({str(d.get("fecha") or "")[:10] for d in pending_days if d.get("fecha")})
    fetch_dates = all_dates or dates
    if not fetch_dates:
        return {"plan": plan, "summary": summary}

    try:
        remote_events = prov.fetch_events(token, min(fetch_dates), max(fetch_dates))
    except Exception as exc:
        summary["errors_count"] = 1
        summary["errors"].append(
            f"Intervals.icu: {_sanitize_provider_error(str(exc)) or 'No se pudo verificar eventos existentes'}"
        )
        return {"plan": plan, "summary": summary}

    today_str = datetime.now(timezone.utc).date().isoformat()
    obsolete_candidates = plan_config.classify_remote_intervals_cleanup(remote_events, dias, today_str)
    obsolete_candidates = _merge_local_legacy_candidates(obsolete_candidates, dias, today_str)
    summary["obsolete_delete_candidates"] = obsolete_candidates

    if delete_obsolete and obsolete_candidates:
        deleted_ext_ids = set()
        failed_dates = set()
        cleared_dates = set()
        local_ids_to_migrate: List[str] = []
        for cand in obsolete_candidates:
            if cand.get("local_only"):
                if cand.get("external_id"):
                    local_ids_to_migrate.append(str(cand["external_id"]))
                    summary["local_migrated_count"] += 1
                    summary["local_migrated_events"].append(cand)
                continue
            ev_id = cand.get("event_id")
            if not ev_id:
                continue
            try:
                if prov.delete_event(token, ev_id):
                    summary["deleted_count"] += 1
                    summary["deleted_events"].append(cand)
                    if cand.get("external_id"):
                        deleted_ext_ids.add(str(cand["external_id"]))
                    if cand.get("fecha"):
                        cleared_dates.add(str(cand["fecha"])[:10])
            except Exception as del_err:
                summary["errors_count"] += 1
                if cand.get("fecha"):
                    failed_dates.add(str(cand["fecha"])[:10])
                summary["errors"].append(
                    f"Error eliminando {cand.get('external_id')}: {_sanitize_provider_error(str(del_err))}"
                )
        # Marcar filas legacy locales como migradas solo si no hubo fallo en el borrado remoto de esa fecha
        safe_cleared_dates = sorted(d for d in cleared_dates if d not in failed_dates)
        if safe_cleared_dates:
            for r in database.find_legacy_garmin_sync_rows_for_dates(safe_cleared_dates):
                local_ids_to_migrate.append(str(r.get("local_session_id") or ""))
        if local_ids_to_migrate:
            database.mark_legacy_garmin_syncs_migrated(local_ids_to_migrate)
        if deleted_ext_ids:
            remote_events = [
                ev for ev in remote_events
                if str(ev.get("external_id") or "").strip() not in deleted_ext_ids
            ]

    if not pending_days:
        return {"plan": plan, "summary": summary}

    existing_ext_ids = {
        str(ev.get("external_id") or "").strip()
        for ev in remote_events
        if isinstance(ev, dict) and ev.get("external_id")
    }
    remote_legacy = plan_config.find_legacy_intervals_events_by_date(remote_events)
    db_legacy = database.find_legacy_garmin_syncs_for_dates(dates)

    allowed_days: List[Dict[str, Any]] = []
    payloads: List[Dict[str, Any]] = []
    ext_ids: List[str] = []
    for d in pending_days:
        f_str = str(d.get("fecha") or "")[:10]
        franja = str(d.get("franja") or "s1")
        ext_id, migrated = plan_config.normalize_weekly_session_id(
            d.get("local_session_id"), f_str, franja
        )
        d["franja"] = franja
        d["local_session_id"] = ext_id
        if migrated:
            leg = list(d.get("migrated_legacy_ids") or [])
            if migrated not in leg:
                leg.append(migrated)
            d["migrated_legacy_ids"] = leg

        conflict = plan_config.check_legacy_date_sync_conflict(
            f_str,
            day_entry=d,
            db_legacy_by_date=db_legacy,
            remote_legacy_by_date=remote_legacy,
        )
        if conflict:
            summary["checked_count"] += 1
            summary["migration_blocked_count"] += 1
            if f_str not in summary["migration_blocked_dates"]:
                summary["migration_blocked_dates"].append(f_str)
            d["garmin_sync_status"] = "migration_blocked"
            summary["sessions"].append({
                "fecha": f_str,
                "dia": d.get("dia"),
                "titulo": d.get("titulo"),
                "status": "migration_blocked",
                "upload_status": "migration_blocked",
                "schedule_status": "migration_blocked",
                "legacy_ids": conflict["legacy_ids"],
                "message": conflict["message"],
            })
            continue

        allowed_days.append(d)
        ext_ids.append(ext_id)
        payloads.append({
            "local_session_id": ext_id,
            "franja": franja,
            "tipo_sesion": d.get("tipo"),
            "fecha": f_str,
            "titulo": d.get("titulo"),
            "detalle": d.get("detalle"),
            "duracion_min": d.get("duracion_min"),
            "phases": d.get("phases", []),
            "ejercicios": d.get("ejercicios", []),
        })

    if payloads:
        try:
            created = prov.push_workouts_bulk(token, payloads)
        except Exception as exc:
            summary["errors_count"] = 1
            summary["errors"].append(f"Intervals.icu: {_sanitize_provider_error(str(exc)) or 'Error sincronizando semana'}")
            return {"plan": plan, "summary": summary}
    else:
        created = []

    by_ext = {str(ev.get("external_id")): ev for ev in created if isinstance(ev, dict) and ev.get("external_id")}
    for idx, d in enumerate(allowed_days):
        summary["checked_count"] += 1
        f_str = str(d.get("fecha") or "")[:10]
        ev = by_ext.get(ext_ids[idx]) or (created[idx] if idx < len(created) and isinstance(created[idx], dict) else {})
        ev_id = str(ev.get("id") or ext_ids[idx])
        is_update = ext_ids[idx] in existing_ext_ids
        d["garmin_workout_id"] = ev_id
        d["garmin_schedule_id"] = f"icu:{ev_id}"
        d["garmin_upload_status"] = "updated" if is_update else "uploaded"
        d["garmin_schedule_status"] = "already_scheduled" if is_update else "scheduled"
        d["garmin_scheduled"] = True
        d["garmin_sync_status"] = "scheduled"
        if is_update:
            summary["updated_count"] += 1
            summary["already_scheduled_count"] += 1
        else:
            summary["uploaded_count"] += 1
            summary["scheduled_new_count"] += 1
        summary["sessions"].append({
            "fecha": f_str,
            "dia": d.get("dia"),
            "titulo": d.get("titulo"),
            "status": "sent",
            "upload_status": d["garmin_upload_status"],
            "schedule_status": d["garmin_schedule_status"],
            "workout_id": ev_id,
            "schedule_id": d["garmin_schedule_id"],
        })

    if uid == "aaron":
        try:
            database.set_setting("locked_weekly_plan", json.dumps(plan, ensure_ascii=False))
        except Exception:
            pass
    return {"plan": plan, "summary": summary}


def publish_workout_to_provider(user_id: str, provider_id: str, workout: Dict[str, Any]) -> Dict[str, Any]:
    """Publishes a structured AaronFit workout to any OAuth2 write-capable provider."""
    import database
    import plan_config

    prov = REGISTRY.get(provider_id)
    if not prov:
        raise ValueError(f"Proveedor no soportado: {provider_id}")
    if not prov.supports_write:
        raise ValueError(f"{prov.display_name} no soporta envío directo de entrenamientos.")
    token = ensure_valid_access_token(user_id, prov.provider_id)

    f_str = str(workout.get("fecha") or "")[:10]
    if f_str:
        day_entry = None
        if str(user_id or "aaron").strip() == "aaron":
            try:
                raw_lp = database.get_setting("locked_weekly_plan")
                if raw_lp:
                    lp = json.loads(raw_lp)
                    for d_item in (lp.get("dias") or []):
                        if isinstance(d_item, dict) and str(d_item.get("fecha") or "")[:10] == f_str:
                            day_entry = d_item
                            break
            except Exception:
                day_entry = None
        db_legacy = database.find_legacy_garmin_syncs_for_dates([f_str])
        remote_legacy: Dict[str, List[str]] = {}
        if isinstance(prov, IntervalsIcuOAuthProvider):
            remote_events = prov.fetch_events(token, f_str, f_str)
            remote_legacy = plan_config.find_legacy_intervals_events_by_date(remote_events)
        conflict = plan_config.check_legacy_date_sync_conflict(
            f_str,
            day_entry=day_entry,
            db_legacy_by_date=db_legacy,
            remote_legacy_by_date=remote_legacy,
        )
        if conflict:
            return {
                "status": "migration_blocked",
                "provider": prov.provider_id,
                "scheduled_date": f_str,
                "legacy_ids": conflict["legacy_ids"],
                "upload_status": "migration_blocked",
                "schedule_status": "migration_blocked",
                "message": conflict["message"],
            }

    res = prov.push_workout(token, workout)
    if res.get("status") == "sent":
        res.setdefault("message", f"Sesión enviada correctamente a {prov.display_name}.")
    return res


def export_workout_ics(workout: Dict[str, Any]) -> str:
    """Exports an AaronFit workout as a standard RFC-5545 .ics calendar event."""
    title = str(workout.get("titulo") or workout.get("nombre") or "Entrenamiento AaronFit").replace("\n", " ").strip()
    desc = str(workout.get("detalle") or workout.get("descripcion") or "Sesión planificada por AaronFit").replace("\n", "\\n").strip()
    day_str = str(workout.get("fecha") or datetime.now(timezone.utc).date().isoformat())[:10].replace("-", "")
    dur_min = max(15, int(round(float(workout.get("duracion_min") or workout.get("duracion_estimada_min") or 45))))
    start_dt = datetime.strptime(day_str + "080000", "%Y%m%d%H%M%S")
    end_dt = start_dt + timedelta(minutes=dur_min)
    uid = hashlib.sha256(f"{day_str}:{title}".encode("utf-8")).hexdigest()[:16] + "@aaronfit"
    return "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AaronFit//Workout Export//ES",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{title}",
        f"DESCRIPTION:{desc}",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ])
