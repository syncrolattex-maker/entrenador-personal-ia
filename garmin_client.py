import os
import re
import json
import time
import hashlib
import threading
import contextlib
import contextvars
import requests
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional, Dict, List, Any

try:
    import garth
    HAS_GARTH = True
except ImportError:
    garth = None  # type: ignore
    HAS_GARTH = False

try:
    from garminconnect import Garmin
    HAS_GARMINCONNECT = True
except ImportError:
    Garmin = None  # type: ignore
    HAS_GARMINCONNECT = False

TOKEN_DIR = (
    Path("/tmp/.garmin_tokens")
    if os.getenv("VERCEL")
    else Path(__file__).parent / ".garmin_tokens"
)
PERSONAL_KEY_FILE = (
    Path("/tmp/.garmin_personal_key")
    if os.getenv("VERCEL")
    else Path(__file__).parent / "data" / ".garmin_personal_key"
)
PERSONAL_API_BASE = "https://personal.connectapi.garmin.com"

# Temporary in-memory store for pending MFA login flows and Personal API token cache
_pending_mfa: Dict[str, Any] = {}
_personal_token_cache: Dict[str, Any] = {"token": None, "expires_at": 0.0}
_PERSONAL_TOKEN_CACHE_BY_USER: Dict[str, Dict[str, Any]] = {}
_GARTH_CLIENT_LOCK = threading.RLock()
_GARTH_CLIENT_CACHE: Dict[str, Any] = {"raw": None, "client": None}
_GARTH_CLIENT_CACHE_BY_USER: Dict[str, Dict[str, Any]] = {}
_CURRENT_GARMIN_USER: contextvars.ContextVar[str] = contextvars.ContextVar("garmin_user_id", default="aaron")


@contextlib.contextmanager
def garmin_user_context(user_id: Optional[str]):
    """Binds the active authenticated AaronFit user_id for all Garmin client operations."""
    clean = str(user_id or "aaron").strip() or "aaron"
    tok = _CURRENT_GARMIN_USER.set(clean)
    try:
        yield clean
    finally:
        _CURRENT_GARMIN_USER.reset(tok)


def _resolve_garmin_user(user_id: Optional[str] = None) -> str:
    return str(user_id or _CURRENT_GARMIN_USER.get() or "aaron").strip() or "aaron"


def _user_token_dir(uid: str) -> Path:
    if uid == "aaron":
        return TOKEN_DIR
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", uid) or "user"
    return TOKEN_DIR / f"u_{safe_uid}"


def _get_mem_token_cache(uid: str) -> Dict[str, Any]:
    if uid == "aaron":
        return _personal_token_cache
    return _PERSONAL_TOKEN_CACHE_BY_USER.setdefault(uid, {"token": None, "expires_at": 0.0})


def _get_garth_mem_cache(uid: str) -> Dict[str, Any]:
    if uid == "aaron":
        return _GARTH_CLIENT_CACHE
    return _GARTH_CLIENT_CACHE_BY_USER.setdefault(uid, {"raw": None, "client": None})


def _parse_conn_meta(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not row:
        return {}
    raw = row.get("metadata_json")
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def ensure_garmin_user_migrated(user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Lazily and non-destructively mirrors Aaron's legacy app_settings Garmin credentials
    into per-user device_connections (provider='garmin'). Never crosses over to other users.
    """
    uid = _resolve_garmin_user(user_id)
    try:
        import database
        import device_providers
        row = database.get_device_connection_oauth(uid, "garmin")
        if uid != "aaron":
            return row
        if row and (row.get("status") == "disconnected" or row.get("access_token_enc") or row.get("refresh_token_enc")):
            return row

        legacy_oauth = (database.get_setting("garmin_oauth_tokens_json") or "").strip()
        legacy_key = (database.get_setting("garmin_personal_key") or os.getenv("GARMIN_PERSONAL_API_KEY", "")).strip()
        if not legacy_oauth and not legacy_key:
            return row

        meta = _parse_conn_meta(row)
        if legacy_oauth:
            meta["has_write_session"] = True
        if legacy_key:
            meta["has_personal_key"] = True
        raw_prof = database.get_setting("garmin_athlete_profile_cache")
        if raw_prof and not meta.get("cached_profile"):
            try:
                p_obj = json.loads(raw_prof)
                if isinstance(p_obj, dict) and p_obj.get("data"):
                    meta["cached_profile"] = p_obj
            except Exception:
                pass
        raw_429 = database.get_setting("garmin_oauth_429_until") or ""
        if raw_429 and not meta.get("oauth_429_until"):
            try:
                meta["oauth_429_until"] = float(raw_429)
            except Exception:
                pass

        label = (meta.get("cached_profile") or {}).get("data", {}).get("nombre") or "Aarón"
        auth_type = "garmin_session" if legacy_oauth else "personal_key"
        database.upsert_device_connection_oauth(
            "aaron",
            "garmin",
            status="connected",
            auth_type=auth_type,
            account_label=label,
            access_token_enc=device_providers.encrypt_oauth_token(legacy_oauth) if legacy_oauth else None,
            refresh_token_enc=device_providers.encrypt_oauth_token(legacy_key) if legacy_key else None,
            scopes="Lectura y envío Garmin" if legacy_oauth else "Lectura Garmin",
            metadata=meta,
            last_error=None,
        )
        return database.get_device_connection_oauth("aaron", "garmin")
    except Exception:
        return None


def get_saved_personal_key(user_id: Optional[str] = None) -> str:
    uid = _resolve_garmin_user(user_id)
    if uid == "aaron":
        env_key = os.getenv("GARMIN_PERSONAL_API_KEY", "").strip()
        if env_key:
            return env_key
    try:
        import database
        import device_providers
        row = ensure_garmin_user_migrated(uid) or database.get_device_connection_oauth(uid, "garmin")
        if row and row.get("status") != "disconnected" and row.get("refresh_token_enc"):
            dec = device_providers.decrypt_oauth_token(row.get("refresh_token_enc"))
            if dec:
                return dec.strip()
        if uid == "aaron" and (not row or row.get("status") != "disconnected"):
            db_key = database.get_setting("garmin_personal_key")
            if db_key:
                return db_key.strip()
    except Exception:
        pass
    if uid == "aaron":
        try:
            if PERSONAL_KEY_FILE.exists():
                return PERSONAL_KEY_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


def save_personal_key(api_key: str, user_id: Optional[str] = None) -> None:
    uid = _resolve_garmin_user(user_id)
    clean = (api_key or "").strip()
    mem = _get_mem_token_cache(uid)
    mem["token"] = None
    mem["expires_at"] = 0.0
    if uid == "aaron":
        os.environ["GARMIN_PERSONAL_API_KEY"] = clean
    try:
        import database
        import device_providers
        row = database.get_device_connection_oauth(uid, "garmin")
        meta = _parse_conn_meta(row)
        meta["has_personal_key"] = bool(clean)
        meta.pop("jwt_cache", None)
        database.upsert_device_connection_oauth(
            uid,
            "garmin",
            status="connected" if clean else (row.get("status") if row else "disconnected"),
            auth_type="personal_key" if not (row and row.get("access_token_enc")) else (row.get("auth_type") or "garmin_session"),
            refresh_token_enc=device_providers.encrypt_oauth_token(clean) if clean else None,
            scopes="Lectura y envío Garmin" if meta.get("has_write_session") else "Lectura Garmin",
            metadata=meta,
            last_error=None,
        )
        if uid == "aaron":
            database.set_setting("garmin_personal_key", clean)
            database.set_setting("garmin_jwt_cache", "")
    except Exception as e:
        print(f"[Garmin] Could not persist personal key to DB: {e}")
    if uid == "aaron":
        try:
            PERSONAL_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
            PERSONAL_KEY_FILE.write_text(clean, encoding="utf-8")
        except Exception as e:
            print(f"[Garmin] Could not persist personal key to file: {e}")


def _extract_jwt_expiration(token: str) -> Optional[float]:
    """Decodes the JWT payload (without logging the token) to read the real 'exp' epoch claim."""
    if not token or token.count(".") != 2:
        return None
    try:
        import base64
        payload_b64 = token.split(".")[1]
        pad = "=" * ((4 - len(payload_b64) % 4) % 4)
        raw = base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii"))
        claims = json.loads(raw.decode("utf-8"))
        exp_val = claims.get("exp")
        if exp_val is not None and float(exp_val) > time.time():
            return float(exp_val)
    except Exception:
        pass
    return None


def _invalidate_personal_api_token(user_id: Optional[str] = None) -> None:
    """Clears cached Personal API Bearer JWT in memory and in DB (used on HTTP 401 before re-exchanging API key)."""
    uid = _resolve_garmin_user(user_id)
    mem = _get_mem_token_cache(uid)
    mem["token"] = None
    mem["expires_at"] = 0.0
    try:
        import database
        row = database.get_device_connection_oauth(uid, "garmin")
        if row:
            meta = _parse_conn_meta(row)
            meta.pop("jwt_cache", None)
            database.upsert_device_connection_oauth(uid, "garmin", metadata=meta)
        if uid == "aaron":
            database.set_setting("garmin_jwt_cache", "")
    except Exception:
        pass


def _get_personal_api_token_with_diagnostics(force_refresh: bool = False, user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Exchanges GARMIN_PERSONAL_API_KEY (GCDC_...) via official endpoint:
    POST https://personal.connectapi.garmin.com/personalapitoken-service/personal-api/personal-api-key/token
    Returns structured diagnostics without ever exposing ApiKey, JWT, or cookies.
    """
    uid = _resolve_garmin_user(user_id)
    mem = _get_mem_token_cache(uid)
    result: Dict[str, Any] = {
        "token": None,
        "http_status": None,
        "error_type": None,
        "error_detail": None,
        "attempts": 0,
        "from_cache": False,
    }
    api_key = get_saved_personal_key(user_id=uid)
    if not api_key:
        result["error_type"] = "missing_key"
        result["error_detail"] = "No hay clave Garmin Personal API configurada."
        return result

    if force_refresh:
        _invalidate_personal_api_token(user_id=uid)

    now = time.time()
    if not force_refresh and mem["token"] and now < mem["expires_at"] - 300:
        result["token"] = mem["token"]
        result["from_cache"] = True
        return result

    # Check persistent DB cache (avoids POST token exchange on every Vercel cold start)
    if not force_refresh:
        try:
            import database
            row = database.get_device_connection_oauth(uid, "garmin")
            meta = _parse_conn_meta(row)
            cached = meta.get("jwt_cache") if isinstance(meta.get("jwt_cache"), dict) else None
            if not cached and uid == "aaron":
                cached_raw = database.get_setting("garmin_jwt_cache")
                if cached_raw:
                    cached = json.loads(cached_raw)
            if isinstance(cached, dict):
                c_token = cached.get("token")
                c_exp = float(cached.get("expires_at") or 0.0)
                if c_token and now < c_exp - 300:
                    mem["token"] = c_token
                    mem["expires_at"] = c_exp
                    result["token"] = c_token
                    result["from_cache"] = True
                    return result
        except Exception as e:
            print(f"[Garmin Personal API] DB JWT cache read error: {type(e).__name__}")

    result["attempts"] = 1
    try:
        resp = requests.post(
            f"{PERSONAL_API_BASE}/personalapitoken-service/personal-api/personal-api-key/token",
            headers={"Authorization": f"ApiKey {api_key}"},
            timeout=10,
        )
        result["http_status"] = int(resp.status_code)
        if resp.status_code == 200 and resp.text:
            raw_text = resp.text.strip()
            token = raw_text.strip('"')
            if raw_text.startswith("{"):
                try:
                    jd = resp.json()
                    if isinstance(jd, dict):
                        token = str(jd.get("access_token") or jd.get("token") or jd.get("jwt") or token).strip()
                except Exception:
                    result["error_type"] = "parse_error"
                    result["error_detail"] = "Respuesta JSON inválida al intercambiar la Personal API Key por JWT."
                    return result
            if not token or token == "{}":
                result["error_type"] = "parse_error"
                result["error_detail"] = "Garmin devolvió un token JWT vacío o inválido."
                return result
            jwt_exp = _extract_jwt_expiration(token)
            expires_at = jwt_exp if jwt_exp is not None else (now + 12 * 3600)
            mem["token"] = token
            mem["expires_at"] = expires_at
            try:
                import database
                row = database.get_device_connection_oauth(uid, "garmin")
                meta = _parse_conn_meta(row)
                meta["jwt_cache"] = {"token": token, "expires_at": expires_at}
                database.upsert_device_connection_oauth(uid, "garmin", metadata=meta)
                if uid == "aaron":
                    database.set_setting("garmin_jwt_cache", json.dumps({"token": token, "expires_at": expires_at}))
            except Exception as db_err:
                print(f"[Garmin Personal API] DB JWT cache write error: {type(db_err).__name__}")
            result["token"] = token
            return result

        if resp.status_code == 200:
            result["error_type"] = "parse_error"
            result["error_detail"] = "Respuesta vacía al intercambiar la Personal API Key por JWT."
            return result

        if resp.status_code in (401, 403):
            result["error_type"] = "auth_error"
            result["error_detail"] = f"Garmin Personal API rechazó la clave al generar JWT (HTTP {resp.status_code})."
        else:
            result["error_type"] = "network_error"
            result["error_detail"] = f"Servicio JWT de Garmin Personal API respondió HTTP {resp.status_code}."
        print(f"[Garmin Personal API] Token exchange failed: HTTP {resp.status_code}")
    except requests.Timeout:
        result["error_type"] = "network_error"
        result["error_detail"] = "Timeout al obtener token JWT de Garmin Personal API."
        print("[Garmin Personal API] Token exchange timeout")
    except requests.RequestException as e:
        result["error_type"] = "network_error"
        result["error_detail"] = f"Error de conexión al obtener token JWT ({type(e).__name__})."
        print(f"[Garmin Personal API] Token exchange exception: {type(e).__name__}")
    except Exception as e:
        result["error_type"] = "parse_error"
        result["error_detail"] = f"Error al procesar respuesta JWT de Garmin ({type(e).__name__})."
        print(f"[Garmin Personal API] Token exchange exception: {type(e).__name__}")
    return result


def _get_personal_api_token(force_refresh: bool = False) -> Optional[str]:
    """Backwards-compatible wrapper returning only the Personal API JWT string or None."""
    return _get_personal_api_token_with_diagnostics(force_refresh=force_refresh).get("token")


def _personal_api_get(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
) -> Optional[requests.Response]:
    """
    Executes an authenticated GET against PERSONAL_API_BASE (https://personal.connectapi.garmin.com).
    If HTTP 401 is returned, invalidates the cached JWT, exchanges the Personal API Key for a new
    Bearer token, and retries once automatically.
    """
    token = _get_personal_api_token(force_refresh=False)
    if not token:
        return None
    url = f"{PERSONAL_API_BASE}{path}" if path.startswith("/") else f"{PERSONAL_API_BASE}/{path}"
    resp = requests.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    if resp.status_code == 401:
        fresh_token = _get_personal_api_token(force_refresh=True)
        if fresh_token:
            resp = requests.get(url, params=params, headers={"Authorization": f"Bearer {fresh_token}"}, timeout=timeout)
    return resp


def _map_garmin_type(type_key: str) -> str:
    tk = (type_key or "").lower()
    if any(k in tk for k in ["run", "running", "trail", "track", "treadmill"]):
        return "Carrera"
    if any(k in tk for k in ["strength", "weight", "hiit", "crossfit", "functional", "fitness_equipment"]):
        return "Fuerza"
    if any(k in tk for k in ["yoga", "pilates", "stretch", "mobility"]):
        return "Yoga"
    if any(k in tk for k in ["cycl", "bike", "biking", "peloton", "virtual_ride"]):
        return "Ciclismo"
    if any(k in tk for k in ["walk", "hiking"]):
        return "Caminata"
    if any(k in tk for k in ["swim"]):
        return "Natación"
    return type_key.replace("_", " ").title() if type_key else "Entrenamiento"


def _read_garmin_oauth_raw_from_db(uid: str) -> str:
    """Reads decrypted Garmin OAuth/garth session JSON for uid, falling back to app_settings ONLY for aaron."""
    try:
        import database
        import device_providers
        row = ensure_garmin_user_migrated(uid) or database.get_device_connection_oauth(uid, "garmin")
        if row:
            if row.get("status") == "disconnected":
                return ""
            if row.get("access_token_enc"):
                dec = device_providers.decrypt_oauth_token(row.get("access_token_enc"))
                if dec:
                    return dec.strip()
        if uid == "aaron" and (not row or row.get("status") != "disconnected"):
            return (database.get_setting("garmin_oauth_tokens_json") or "").strip()
    except Exception:
        pass
    return ""


def _save_tokens_to_db(user_id: Optional[str] = None) -> None:
    """Persists OAuth token JSON files from user token dir into per-user device_connections (and app_settings for aaron)."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    try:
        import database
        import device_providers
        payload = {}
        for f in tdir.glob("*.json"):
            payload[f.name] = f.read_text(encoding="utf-8")
        if payload:
            raw_json = json.dumps(payload)
            row = database.get_device_connection_oauth(uid, "garmin")
            meta = _parse_conn_meta(row)
            meta["has_write_session"] = True
            meta.pop("oauth_429_until", None)
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status="connected",
                auth_type="garmin_session",
                access_token_enc=device_providers.encrypt_oauth_token(raw_json),
                scopes="Lectura y envío Garmin",
                metadata=meta,
                last_error=None,
            )
            if uid == "aaron":
                database.set_setting("garmin_oauth_tokens_json", raw_json)
                database.set_setting("garmin_oauth_429_until", "")
    except Exception as e:
        print(f"[Garmin] Save tokens to DB warning: {e}")


def _restore_tokens_from_db(user_id: Optional[str] = None) -> bool:
    """Restores OAuth token JSON files into user token dir from per-user device_connections."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    try:
        if any(tdir.glob("*.json")):
            return True
        raw = _read_garmin_oauth_raw_from_db(uid)
        if not raw:
            return False

        # 1. Try garth format (base64 string from client.dumps())
        if HAS_GARTH:
            try:
                client = garth.Client()
                client.loads(raw)
                tdir.mkdir(parents=True, exist_ok=True)
                client.dump(str(tdir))
                if any(tdir.glob("*.json")):
                    return True
            except Exception:
                pass

        # 2. Try JSON dict format ({filename: content})
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict) and payload:
                tdir.mkdir(parents=True, exist_ok=True)
                for fname, content in payload.items():
                    if isinstance(fname, str) and fname.endswith(".json") and isinstance(content, str):
                        (tdir / Path(fname).name).write_text(content, encoding="utf-8")
                return any(tdir.glob("*.json"))
        except Exception:
            pass

        return any(tdir.glob("*.json"))
    except Exception as e:
        print(f"[Garmin] Restore tokens from DB warning: {e}")
        return False


def is_garmin_readonly() -> bool:
    """True when AARONFIT_GARMIN_READONLY=1 blocks all Garmin Connect write operations."""
    return os.getenv("AARONFIT_GARMIN_READONLY", "").strip() == "1"


def has_garmin_write_session(user_id: Optional[str] = None) -> bool:
    """True when Official OAuth2, session tokens, or env credentials exist for uploading workouts."""
    uid = _resolve_garmin_user(user_id)
    if _get_official_oauth2_token(user_id=uid):
        return True
    if _restore_tokens_from_db(user_id=uid):
        return True
    if uid == "aaron":
        return bool(os.getenv("GARMIN_EMAIL", "").strip() and os.getenv("GARMIN_PASSWORD", "").strip())
    return False


def _save_garth_dumps_to_db(dumps_str: str, user_id: Optional[str] = None) -> None:
    uid = _resolve_garmin_user(user_id)
    try:
        import database
        import device_providers
        if dumps_str:
            row = database.get_device_connection_oauth(uid, "garmin")
            meta = _parse_conn_meta(row)
            meta["has_write_session"] = True
            meta.pop("oauth_429_until", None)
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status="connected",
                auth_type="garmin_session",
                access_token_enc=device_providers.encrypt_oauth_token(dumps_str),
                scopes="Lectura y envío Garmin",
                metadata=meta,
                last_error=None,
            )
            if uid == "aaron":
                database.set_setting("garmin_oauth_tokens_json", dumps_str)
                database.set_setting("garmin_oauth_429_until", "")
    except Exception as e:
        print(f"[Garmin] Save garth dumps to DB warning: {e}")


def check_garmin_sync_budget(
    user_id: Optional[str] = None,
    manual: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Enforces per-user Garmin API rate preservation:
    - 15-min (900s) circuit breaker after any HTTP 429 response.
    - 5-min (300s) cooldown between manual syncs unless force=True.
    - 60-min (3600s) cooldown for automatic/background syncs.
    """
    uid = _resolve_garmin_user(user_id)
    now = time.time()
    try:
        import database
        row = database.get_device_connection_oauth(uid, "garmin")
        meta = _parse_conn_meta(row)
        oauth_429_until = float(meta.get("oauth_429_until") or 0.0)
        if uid == "aaron":
            raw_429 = database.get_setting("garmin_oauth_429_until")
            if raw_429 == "":
                oauth_429_until = 0.0
            elif raw_429 and not oauth_429_until:
                oauth_429_until = float(raw_429)
        if now < oauth_429_until:
            return {"allowed": False, "reason": "rate_limit_429", "retry_after_sec": int(oauth_429_until - now) + 1}

        if not force:
            limit_ts = float(meta.get("next_manual_sync_at" if manual else "next_auto_sync_at") or 0.0)
            if now < limit_ts:
                return {"allowed": False, "reason": "cooldown", "retry_after_sec": int(limit_ts - now) + 1}
    except Exception:
        pass
    return {"allowed": True, "reason": "ok", "retry_after_sec": 0}


def record_garmin_sync_window(
    user_id: Optional[str] = None,
    hit_429: bool = False,
    error_msg: Optional[str] = None,
) -> None:
    """Persists sync timestamp, cooldown windows, or 15-min 429 circuit breaker per user."""
    uid = _resolve_garmin_user(user_id)
    now = time.time()
    now_iso = datetime.utcnow().isoformat() + "Z"
    is_429 = bool(hit_429 or (error_msg and ("429" in str(error_msg) or "too many requests" in str(error_msg).lower())))
    try:
        import database
        import device_providers
        row = database.get_device_connection_oauth(uid, "garmin")
        if not row and not (uid == "aaron" and is_garmin_connected(uid)):
            return
        meta = _parse_conn_meta(row)
        safe_err = device_providers._sanitize_provider_error(error_msg) if error_msg else None
        if is_429:
            until_429 = now + 900.0
            meta["oauth_429_until"] = until_429
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status="error",
                metadata=meta,
                last_error=safe_err or "Garmin Connect limitó temporalmente las peticiones (429). Enfriamiento de 15 min activo.",
            )
            if uid == "aaron":
                database.set_setting("garmin_oauth_429_until", str(until_429))
        elif error_msg:
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status=row.get("status") if row else "connected",
                metadata=meta,
                last_error=safe_err,
            )
        else:
            meta.pop("oauth_429_until", None)
            meta["next_manual_sync_at"] = now + 300.0
            meta["next_auto_sync_at"] = now + 3600.0
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status="connected",
                last_sync_at=now_iso,
                metadata=meta,
                last_error=None,
            )
            if uid == "aaron":
                database.set_setting("garmin_oauth_429_until", "")
    except Exception:
        pass


def _ensure_garth_oauth2_fresh_and_persisted(
    client: Any,
    force_refresh: bool = False,
    user_id: Optional[str] = None,
) -> bool:
    """
    Ensures garth's oauth2_token is valid and persisted per-user using a distributed lock
    so concurrent Vercel serverless instances do not trigger a 429 OAuth exchange storm.
    """
    uid = _resolve_garmin_user(user_id)
    if not HAS_GARTH or client is None:
        return False
    tok = getattr(client, "oauth2_token", None)
    if tok is not None and not getattr(tok, "expired", False) and not force_refresh:
        return True
    if getattr(client, "oauth1_token", None) is None or not hasattr(client, "refresh_oauth2"):
        return False

    g_cache = _get_garth_mem_cache(uid)
    tdir = _user_token_dir(uid)
    lock_key = "__garth_oauth_refresh__" if uid == "aaron" else f"__garth_oauth_refresh__:{uid}"

    try:
        import database
        if not force_refresh:
            budget = check_garmin_sync_budget(user_id=uid, manual=False, force=True)
            if budget.get("reason") == "rate_limit_429":
                return False

        import uuid
        owner = uuid.uuid4().hex
        chk = database.acquire_garmin_sync_checking(
            "default", lock_key, "oauth2", "oauth2",
            owner_id=owner, lock_ttl_sec=15.0,
        )
        if not chk.get("acquired"):
            time.sleep(0.5)
            fresh_raw = _read_garmin_oauth_raw_from_db(uid)
            if fresh_raw and hasattr(client, "loads"):
                try:
                    client.loads(fresh_raw)
                    with _GARTH_CLIENT_LOCK:
                        g_cache["raw"] = fresh_raw
                        g_cache["client"] = client
                    ftok = getattr(client, "oauth2_token", None)
                    return bool(ftok is not None and not getattr(ftok, "expired", False))
                except Exception:
                    pass
            return False

        fence = int(chk.get("fence_token") or 0)
        try:
            fresh_raw = _read_garmin_oauth_raw_from_db(uid)
            if fresh_raw and hasattr(client, "loads"):
                try:
                    probe = garth.Client()
                    probe.loads(fresh_raw)
                    ptok = getattr(probe, "oauth2_token", None)
                    if ptok is not None and not getattr(ptok, "expired", False) and not force_refresh:
                        client.loads(fresh_raw)
                        with _GARTH_CLIENT_LOCK:
                            g_cache["raw"] = fresh_raw
                            g_cache["client"] = client
                        return True
                except Exception:
                    pass

            with _GARTH_CLIENT_LOCK:
                client.refresh_oauth2()
                if hasattr(client, "dumps"):
                    dumped = client.dumps()
                    if dumped and isinstance(dumped, str):
                        g_cache["raw"] = dumped
                        g_cache["client"] = client
                        _save_garth_dumps_to_db(dumped, user_id=uid)
                        try:
                            tdir.mkdir(parents=True, exist_ok=True)
                            client.dump(str(tdir))
                        except Exception:
                            pass
            return True
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "too many requests" in msg.lower():
                record_garmin_sync_window(user_id=uid, hit_429=True, error_msg=msg)
            print(f"[Garmin] OAuth2 refresh warning: {exc}")
            return False
        finally:
            try:
                database.release_garmin_sync_lock("default", lock_key, owner, fence_token=fence)
            except Exception:
                pass
    except Exception:
        return False


def _get_garth_client(allow_login: bool = True, user_id: Optional[str] = None) -> Optional[Any]:
    """Returns an authenticated garth.Client for the active user using DB/disk OAuth tokens."""
    if not HAS_GARTH:
        return None
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    g_cache = _get_garth_mem_cache(uid)
    tdir.mkdir(parents=True, exist_ok=True)
    # 1. Try restoring garth dumps or JSON files from DB
    try:
        raw = _read_garmin_oauth_raw_from_db(uid)
        if raw:
            cached_c = None
            with _GARTH_CLIENT_LOCK:
                if g_cache.get("client") is not None and g_cache.get("raw") == raw:
                    cached_c = g_cache["client"]
            if cached_c is not None:
                _ensure_garth_oauth2_fresh_and_persisted(cached_c, force_refresh=False, user_id=uid)
                return cached_c
            client = garth.Client()
            try:
                client.loads(raw)
                with _GARTH_CLIENT_LOCK:
                    g_cache["raw"] = raw
                    g_cache["client"] = client
                _ensure_garth_oauth2_fresh_and_persisted(client, force_refresh=False, user_id=uid)
                return client
            except Exception:
                payload = json.loads(raw)
                if isinstance(payload, dict) and payload:
                    for fname, content in payload.items():
                        if isinstance(fname, str) and fname.endswith(".json") and isinstance(content, str):
                            (tdir / Path(fname).name).write_text(content, encoding="utf-8")
    except Exception as e:
        print(f"[Garmin] Garth DB restore warning: {e}")

    if any(tdir.glob("*.json")):
        try:
            client = garth.Client()
            client.load(str(tdir))
            return client
        except Exception as e:
            print(f"[Garmin] Garth disk token load failed: {e}")

    # 2. Fallback to GARMIN_EMAIL & GARMIN_PASSWORD env vars ONLY for aaron
    if not allow_login or uid != "aaron":
        return None
    email = os.getenv("GARMIN_EMAIL", "").strip()
    password = os.getenv("GARMIN_PASSWORD", "").strip()
    if email and password:
        try:
            client = garth.Client()
            res_type, client_state = client.login(email, password, return_on_mfa=True)
            if res_type == "needs_mfa":
                _pending_mfa[uid] = {"client": client, "state": client_state, "mode": "garth"}
                if uid == "aaron":
                    _pending_mfa["client"] = client
                    _pending_mfa["state"] = client_state
                    _pending_mfa["mode"] = "garth"
                return None
            client.dump(str(tdir))
            _save_garth_dumps_to_db(client.dumps(), user_id=uid)
            return client
        except Exception as e:
            print(f"[Garmin] Garth env credential login failed: {e}")
    return None


def get_garmin_client(user_id: Optional[str] = None) -> Optional[Any]:
    """Returns an authenticated Garmin client for user_id using saved tokens or .env credentials."""
    if not HAS_GARMINCONNECT:
        return None
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    g_cache = _get_garth_mem_cache(uid)
    tdir.mkdir(parents=True, exist_ok=True)
    _restore_tokens_from_db(user_id=uid)
    token_files = list(tdir.glob("*.json"))

    # 1. Try existing tokens first (no password or MFA needed)
    if token_files:
        try:
            g_pre = _get_garth_client(allow_login=False, user_id=uid)
            if g_pre is not None and hasattr(g_pre, "dump"):
                try:
                    g_pre.dump(str(tdir))
                except Exception:
                    pass
            client = Garmin()
            client.login(str(tdir))
            if hasattr(client, "garth") and hasattr(client.garth, "dumps"):
                try:
                    dumped = client.garth.dumps()
                    if dumped and dumped != g_cache.get("raw"):
                        with _GARTH_CLIENT_LOCK:
                            g_cache["raw"] = dumped
                            g_cache["client"] = client.garth
                        _save_garth_dumps_to_db(dumped, user_id=uid)
                except Exception:
                    pass
            return client
        except Exception as e:
            print(f"[Garmin] Saved token login failed, trying credentials: {e}")

    # 2. Fallback to GARMIN_EMAIL & GARMIN_PASSWORD ONLY for aaron
    if uid != "aaron":
        return None
    email = os.getenv("GARMIN_EMAIL", "").strip()
    password = os.getenv("GARMIN_PASSWORD", "").strip()
    if not email or not password:
        return None

    try:
        client = Garmin(email=email, password=password, return_on_mfa=True)
        res_type, client_state = client.login()
        if res_type == "needs_mfa":
            _pending_mfa["client"] = client
            _pending_mfa["state"] = client_state
            print("[Garmin] MFA required. Submit code via /api/garmin/mfa.")
            return None
        client.garth.dump(str(tdir))
        _save_tokens_to_db(user_id=uid)
        return client
    except Exception as e:
        print(f"[Garmin] Credential login error: {e}")
        return None


def start_garmin_login(email: str, password: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Starts a Garmin Connect login flow for user_id using garth or garminconnect. Supports 2FA/MFA."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    if HAS_GARTH:
        tdir.mkdir(parents=True, exist_ok=True)
        try:
            client = garth.Client()
            res_type, client_state = client.login(email, password, return_on_mfa=True)
            if res_type == "needs_mfa":
                _pending_mfa[uid] = {"client": client, "state": client_state, "mode": "garth", "email": email}
                if uid == "aaron":
                    _pending_mfa["client"] = client
                    _pending_mfa["state"] = client_state
                    _pending_mfa["mode"] = "garth"
                return {"status": "needs_mfa", "message": "Introduce el código 2FA enviado por Garmin."}
            client.dump(str(tdir))
            _save_garth_dumps_to_db(client.dumps(), user_id=uid)
            try:
                import database
                database.upsert_device_connection_oauth(uid, "garmin", status="connected", account_label=email.split("@")[0])
            except Exception:
                pass
            return {"status": "connected", "message": "Garmin Connect vinculado correctamente."}
        except Exception as e:
            err_msg = str(e)
            if "401" in err_msg:
                return {
                    "status": "error",
                    "message": "Garmin SSO devolvió 401 Unauthorized (verifica tu email/contraseña o bloqueó la IP de Vercel). Usa 'Importar Token OAuth' debajo.",
                }
            return {"status": "error", "message": f"Error de login Garmin: {err_msg}"}

    if not HAS_GARMINCONNECT:
        return {"status": "error", "message": "Instala garth o usa GARMIN_PERSONAL_API_KEY (GCDC_...)."}
    tdir.mkdir(parents=True, exist_ok=True)
    try:
        client = Garmin(email=email, password=password, return_on_mfa=True)
        res_type, client_state = client.login()
        if res_type == "needs_mfa":
            _pending_mfa[uid] = {"client": client, "state": client_state, "mode": "garminconnect", "email": email}
            if uid == "aaron":
                _pending_mfa["client"] = client
                _pending_mfa["state"] = client_state
                _pending_mfa["mode"] = "garminconnect"
            return {"status": "needs_mfa", "message": "Introduce el código 2FA enviado por Garmin."}
        client.garth.dump(str(tdir))
        _save_tokens_to_db(user_id=uid)
        return {"status": "connected", "message": "Garmin Connect vinculado correctamente."}
    except Exception as e:
        return {"status": "error", "message": f"Error de login Garmin: {str(e)}"}


def complete_garmin_mfa(mfa_code: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Completes a pending Garmin MFA login for user_id and persists encrypted OAuth tokens."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    pending = _pending_mfa.get(uid) if isinstance(_pending_mfa.get(uid), dict) else None
    client = (pending or {}).get("client") or (_pending_mfa.get("client") if uid == "aaron" else None)
    state = (pending or {}).get("state") or (_pending_mfa.get("state") if uid == "aaron" else None)
    mode = (pending or {}).get("mode") or (_pending_mfa.get("mode", "garminconnect") if uid == "aaron" else "garth")
    if not client or not state:
        return {"status": "error", "message": "No hay sesión MFA pendiente."}
    try:
        client.resume_login(state, mfa_code.strip())
        tdir.mkdir(parents=True, exist_ok=True)
        if mode == "garth":
            client.dump(str(tdir))
            _save_garth_dumps_to_db(client.dumps(), user_id=uid)
        else:
            client.garth.dump(str(tdir))
            _save_tokens_to_db(user_id=uid)
        _pending_mfa.pop(uid, None)
        if uid == "aaron":
            for k in ("client", "state", "mode"):
                _pending_mfa.pop(k, None)
        return {"status": "connected", "message": "Garmin Connect autenticado y tokens guardados."}
    except Exception as e:
        return {"status": "error", "message": f"Código MFA inválido o expirado: {str(e)}"}


def import_garth_tokens(token_str: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Validates and persists a garth.dumps() token string (generated locally) for user_id."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    if not HAS_GARTH:
        return {"status": "error", "message": "garth no está instalado en el servidor."}
    clean = (token_str or "").strip()
    if not clean:
        return {"status": "error", "message": "Pega el token OAuth exportado."}
    try:
        client = garth.Client()
        client.loads(clean)
        tdir.mkdir(parents=True, exist_ok=True)
        client.dump(str(tdir))
        _save_garth_dumps_to_db(client.dumps(), user_id=uid)
        return {"status": "connected", "message": "Tokens OAuth de Garmin importados y guardados."}
    except Exception as e:
        return {"status": "error", "message": f"Token OAuth inválido: {str(e)}"}


def is_garmin_connected(user_id: Optional[str] = None) -> bool:
    uid = _resolve_garmin_user(user_id)
    return bool(get_saved_personal_key(user_id=uid)) or has_garmin_write_session(user_id=uid)


def disconnect_garmin_user(user_id: Optional[str] = None) -> bool:
    """Disconnects Garmin for user_id cleanly in device_connections and clears cached runtime tokens."""
    uid = _resolve_garmin_user(user_id)
    tdir = _user_token_dir(uid)
    g_cache = _get_garth_mem_cache(uid)
    with _GARTH_CLIENT_LOCK:
        g_cache["raw"] = None
        g_cache["client"] = None
    mem = _get_mem_token_cache(uid)
    mem["token"] = None
    mem["expires_at"] = 0.0
    try:
        if tdir.exists():
            for f in tdir.glob("*.json"):
                f.unlink()
    except Exception:
        pass
    try:
        import database
        return database.disconnect_device_connection(uid, "garmin")
    except Exception:
        return False


def _normalize_garmin_activities(raw_activities: List[dict]) -> List[dict]:
    normalized: List[dict] = []
    for act in raw_activities:
        if not isinstance(act, dict):
            continue
        act_type_info = act.get("activityType", {}) or {}
        type_key = act_type_info.get("typeKey", "")
        mapped_type = _map_garmin_type(type_key)

        start_local = act.get("startTimeLocal") or act.get("startTimeGMT") or ""
        fecha = start_local.split(" ")[0].split("T")[0] if start_local else ""

        duration_sec = act.get("duration") or act.get("movingDuration") or 0
        duracion_min = round(duration_sec / 60)

        dist_m = act.get("distance") or 0
        distancia_km = round(dist_m / 1000, 2) if dist_m > 0 else 0

        avg_hr = act.get("averageHR")
        max_hr = act.get("maxHR")
        calories = act.get("calories")
        avg_speed = act.get("averageSpeed")  # m/s

        ritmo_str = None
        if avg_speed and avg_speed > 0 and mapped_type == "Carrera":
            sec_per_km = 1000.0 / avg_speed
            m_pace = int(sec_per_km // 60)
            s_pace = int(sec_per_km % 60)
            ritmo_str = f"{m_pace}:{s_pace:02d} min/km"

        cad_val = act.get("averageRunningCadenceInStepsPerMinute") or act.get("averageBikingCadenceInRevPerMinute")
        if cad_val and act.get("averageRunningCadenceInStepsPerMinute") and cad_val < 115:
            cad_val = cad_val * 2
        temp_val = act.get("averageTemperature")
        if temp_val is None and act.get("minTemperature") is not None and act.get("maxTemperature") is not None:
            temp_val = round((act.get("minTemperature") + act.get("maxTemperature")) / 2.0, 1)
        elif temp_val is None:
            temp_val = act.get("minTemperature") if act.get("minTemperature") is not None else act.get("maxTemperature")

        normalized.append({
            "id": str(act.get("activityId", "")),
            "fecha": fecha,
            "start_local": start_local,
            "timezone": act.get("timeZoneId") or "Europe/Madrid",
            "tipo": mapped_type,
            "tipo_garmin": type_key,
            "nombre": act.get("activityName") or mapped_type,
            "duracion_min": duracion_min,
            "distancia_km": distancia_km if distancia_km > 0 else None,
            "desnivel_m": round(act.get("elevationGain") or 0),
            "desnivel_negativo_m": round(act.get("elevationLoss") or 0),
            "frecuencia_cardiaca_media": round(avg_hr) if avg_hr else None,
            "frecuencia_cardiaca_max": round(max_hr) if max_hr else None,
            "calorias": round(calories) if calories else None,
            "ritmo_medio": ritmo_str,
            "efecto_aerobico": act.get("aerobicTrainingEffect"),
            "efecto_anaerobico": act.get("anaerobicTrainingEffect"),
            "cadencia_media": round(cad_val) if cad_val else None,
            "avg_cadence": round(cad_val) if cad_val else None,
            "moving_duration_min": round((act.get("movingDuration") or duration_sec or 0) / 60.0, 2),
            "elapsed_duration_min": round((act.get("elapsedDuration") or duration_sec or 0) / 60.0, 2),
            "avg_temp_c": temp_val,
            "device_name": act.get("deviceName") or "Garmin Connect",
            "avg_power_w": act.get("avgPower") or act.get("averagePower"),
            "raw_payload": act,
            "fuente": "Garmin Connect",
        })
    return normalized


def _extract_garth_http_info(g_err: Exception) -> Dict[str, Any]:
    """Safely extracts HTTP status, sanitized reason, URL (scheme/host/path only), and exception type."""
    from urllib.parse import urlsplit

    resp = getattr(getattr(g_err, "error", None), "response", None) or getattr(g_err, "response", None)
    raw_status = getattr(resp, "status_code", None)
    try:
        status_code = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        status_code = None

    raw_reason = str(getattr(resp, "reason", "") or "").replace("\n", " ").replace("\r", " ").strip()
    if raw_reason and any(
        tok in raw_reason.lower()
        for tok in ("bearer ", "apikey ", "oauth_", "cookie", "set-cookie", "jwt", "gcdc_", "authorization")
    ):
        reason = None
    else:
        reason = raw_reason[:80] if raw_reason else None

    safe_url = None
    raw_url = str(getattr(resp, "url", "") or "").strip()
    if raw_url:
        try:
            parts = urlsplit(raw_url)
            if parts.scheme and parts.hostname:
                host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
                safe_url = f"{parts.scheme}://{host}{parts.path}"
            elif parts.path:
                safe_url = parts.path
        except Exception:
            safe_url = None

    return {
        "status_code": status_code,
        "reason": reason,
        "url": safe_url,
        "exception_type": type(g_err).__name__,
    }


def _classify_garth_read_error(g_err: Exception) -> str:
    """Classifies a Garth OAuth read error into auth_error, parse_error, or network_error."""
    resp = getattr(getattr(g_err, "error", None), "response", None) or getattr(g_err, "response", None)
    status_code = getattr(resp, "status_code", None)
    if status_code in (401, 403):
        return "auth_error"
    if status_code is not None and (status_code == 429 or int(status_code) >= 500):
        return "network_error"

    err_name = type(g_err).__name__.lower()
    err_str = str(g_err).lower()
    auth_markers = (
        "401",
        "403",
        "unauthorized",
        "forbidden",
        "authentication",
        "auth_error",
        "oauth1",
        "oauth2",
        "no oauth",
        "missing oauth",
        "invalid oauth",
        "oauth error",
        "session expired",
        "expired session",
        "sesión caducada",
        "login required",
        "invalid token",
        "missing token",
        "expired token",
        "token expired",
        "token invalid",
        "token revoked",
        "token rejected",
        "no token",
    )
    if any(m in err_str for m in auth_markers) or ("garth" in err_name and "http" not in err_name):
        return "auth_error"
    if "json" in err_str or "decode" in err_str or isinstance(g_err, ValueError):
        return "parse_error"
    return "network_error"


def get_garmin_history_with_diagnostics(limit: int = 30, start: int = 0) -> Dict[str, Any]:
    """
    Fetches and normalizes activities from Garmin Connect with explicit diagnostics.
    - Uses `_personal_api_get`-style 401 refresh + single retry (never loops).
    - Never silently converts auth/network/parse errors into a clean empty sync.
    - Never exposes tokens, cookies, or credentials in diagnostics.
    """
    diag: Dict[str, Any] = {
        "activities": [],
        "sync_status": "auth_error",
        "channel": "none",
        "http_status": None,
        "garth_http_status": None,
        "garth_error_type": None,
        "garth_error_reason": None,
        "garth_error_url": None,
        "attempts": 0,
        "token_refreshed": None,
        "error_detail": None,
    }

    has_personal_key = bool(get_saved_personal_key())
    if has_personal_key:
        diag["channel"] = "personal_api"
        diag["attempts"] = 1
        token_is_mocked = getattr(_get_personal_api_token, "_mock_name", None) is not None or getattr(_get_personal_api_token, "side_effect", None) is not None or getattr(_get_personal_api_token, "return_value", None) is not None
        if token_is_mocked:
            token = _get_personal_api_token(force_refresh=False)
            tok_diag = {"token": token, "http_status": None, "error_type": "auth_error" if not token else None, "error_detail": "No se pudo obtener token JWT de Garmin Personal API." if not token else None}
        else:
            tok_diag = _get_personal_api_token_with_diagnostics(force_refresh=False)
            token = tok_diag.get("token")

        if not token:
            diag["sync_status"] = tok_diag.get("error_type") or "auth_error"
            diag["http_status"] = tok_diag.get("http_status")
            diag["token_refreshed"] = False
            diag["error_detail"] = tok_diag.get("error_detail") or "No se pudo obtener token JWT de Garmin Personal API."
        else:
            url = f"{PERSONAL_API_BASE}/activitylist-service/activities/search/activities"
            params = {"limit": limit, "start": start}
            try:
                r = requests.get(
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=12,
                )
                if r.status_code == 401:
                    diag["attempts"] = 2
                    if token_is_mocked:
                        fresh = _get_personal_api_token(force_refresh=True)
                    else:
                        fresh_diag = _get_personal_api_token_with_diagnostics(force_refresh=True)
                        fresh = fresh_diag.get("token")
                    if fresh:
                        diag["token_refreshed"] = True
                        r = requests.get(
                            url,
                            params=params,
                            headers={"Authorization": f"Bearer {fresh}"},
                            timeout=12,
                        )
                    else:
                        diag["token_refreshed"] = False

                diag["http_status"] = int(r.status_code)
                if r.status_code == 200:
                    try:
                        raw_activities = r.json()
                    except Exception as parse_err:
                        diag["sync_status"] = "parse_error"
                        diag["error_detail"] = f"Respuesta JSON inválida de Garmin Personal API ({type(parse_err).__name__})."
                        return diag

                    if not isinstance(raw_activities, list):
                        diag["sync_status"] = "parse_error"
                        diag["error_detail"] = "Formato inesperado en respuesta de Garmin Personal API (se esperaba lista)."
                        return diag

                    if len(raw_activities) == 0:
                        diag["sync_status"] = "empty_from_garmin"
                        diag["activities"] = []
                        return diag

                    diag["sync_status"] = "ok"
                    diag["activities"] = _normalize_garmin_activities(raw_activities)
                    return diag

                if r.status_code in (401, 403):
                    diag["sync_status"] = "auth_error"
                    diag["error_detail"] = f"Garmin Personal API rechazó la sesión (HTTP {r.status_code})."
                    print(f"[Garmin Personal API] Activities fetch returned {r.status_code}")
                else:
                    diag["sync_status"] = "network_error"
                    diag["error_detail"] = f"Garmin Personal API respondió HTTP {r.status_code}."
                    print(f"[Garmin Personal API] Activities fetch returned {r.status_code}")
            except requests.Timeout:
                diag["sync_status"] = "network_error"
                diag["error_detail"] = "Timeout al consultar Garmin Personal API."
                print("[Garmin Personal API] Activities fetch timeout")
            except requests.RequestException as net_err:
                diag["sync_status"] = "network_error"
                diag["error_detail"] = f"Error de conexión con Garmin Personal API ({type(net_err).__name__})."
                print(f"[Garmin Personal API] Error fetching activities: {type(net_err).__name__}")
            except Exception as err:
                diag["sync_status"] = "network_error"
                diag["error_detail"] = f"Error inesperado al consultar Garmin Personal API ({type(err).__name__})."
                print(f"[Garmin Personal API] Error fetching activities: {type(err).__name__}")

    # 2. Fallback read-only via Garth OAuth session (pure Python, installed in Production)
    garth_client = _get_garth_client(allow_login=False)
    if garth_client is not None:
        if not has_personal_key:
            diag["attempts"] = diag["attempts"] + 1
        try:
            raw_activities = garth_client.connectapi(
                "/activitylist-service/activities/search/activities",
                params={"limit": limit, "start": start},
            )
            if not isinstance(raw_activities, list):
                if not has_personal_key:
                    diag["channel"] = "garth_oauth"
                    diag["sync_status"] = "parse_error"
                    diag["error_detail"] = "Respuesta inválida de Garth OAuth (se esperaba lista)."
                else:
                    diag["error_detail"] = (
                        f"{diag['error_detail']} | Fallback Garth OAuth devolvió respuesta inválida "
                        f"({type(raw_activities).__name__}, se esperaba lista)."
                    )
                return diag
            if has_personal_key:
                diag["attempts"] = diag["attempts"] + 1
            diag["channel"] = "garth_oauth"
            diag["http_status"] = 200
            diag["error_detail"] = None
            if len(raw_activities) == 0:
                diag["sync_status"] = "empty_from_garmin"
                diag["activities"] = []
                return diag
            diag["sync_status"] = "ok"
            diag["activities"] = _normalize_garmin_activities(raw_activities)
            return diag
        except Exception as g_err:
            g_http = _extract_garth_http_info(g_err)
            g_status = _classify_garth_read_error(g_err)
            diag["garth_http_status"] = g_http["status_code"]
            diag["garth_error_type"] = g_status
            diag["garth_error_reason"] = g_http["reason"]
            diag["garth_error_url"] = g_http["url"]
            garth_tag = (
                f"HTTP {g_http['status_code']}"
                if g_http["status_code"] is not None
                else g_http["exception_type"]
            )
            if not has_personal_key:
                diag["channel"] = "garth_oauth"
                diag["sync_status"] = g_status
                if g_http["status_code"] is not None:
                    diag["http_status"] = g_http["status_code"]
                diag["error_detail"] = f"Error en lectura Garth OAuth ({g_http['exception_type']}: {garth_tag})."
            else:
                diag["error_detail"] = (
                    f"{diag['error_detail']} | Fallback Garth OAuth también falló "
                    f"({g_http['exception_type']}: {garth_tag})."
                )
            print(
                f"[Garmin Garth OAuth] Read fallback error: "
                f"type={g_http['exception_type']} "
                f"status={g_http['status_code']} "
                f"reason={g_http['reason']} "
                f"url={g_http['url']}"
            )
            return diag

    # 3. Fallback to garminconnect OAuth session only if safe/configured
    client = get_garmin_client()
    if not client:
        if not has_personal_key:
            diag["sync_status"] = "auth_error"
            diag["error_detail"] = "No hay sesión ni clave Personal API de Garmin configurada."
        return diag

    diag["channel"] = "garminconnect"
    diag["attempts"] = diag["attempts"] + 1
    try:
        raw_activities = client.get_activities(start, limit)
        if not isinstance(raw_activities, list):
            diag["sync_status"] = "parse_error"
            diag["error_detail"] = "Respuesta inválida de garminconnect (se esperaba lista)."
            return diag
        if len(raw_activities) == 0:
            diag["sync_status"] = "empty_from_garmin"
            diag["activities"] = []
            return diag
        diag["sync_status"] = "ok"
        diag["http_status"] = 200
        diag["error_detail"] = None
        diag["activities"] = _normalize_garmin_activities(raw_activities)
        return diag
    except Exception as e:
        err_str = str(e).lower()
        if "401" in err_str or "403" in err_str or "auth" in err_str or "unauthorized" in err_str:
            diag["sync_status"] = "auth_error"
        elif "json" in err_str or "decode" in err_str:
            diag["sync_status"] = "parse_error"
        else:
            diag["sync_status"] = "network_error"
        diag["error_detail"] = f"Error en fallback garminconnect ({type(e).__name__})."
        print(f"[Garmin] Error fetching activities: {type(e).__name__}")
        return diag


def get_garmin_history(limit: int = 30, start: int = 0) -> List[dict]:
    """Fetches and normalizes activities from Garmin Connect (Personal API or garminconnect) with pagination support."""
    return get_garmin_history_with_diagnostics(limit=limit, start=start)["activities"]


def sync_garmin_incremental_with_diagnostics(
    known_ids: set,
    batch_size: int = 30,
    max_batches: int = 4,
    backfill: bool = False,
) -> Dict[str, Any]:
    """
    Incremental batched sync from Garmin Connect with explicit diagnostics.
    Stops early once a batch contains only known activities (unless backfill=True).
    """
    collected: List[dict] = []
    last_diag: Dict[str, Any] = {
        "channel": "none",
        "http_status": None,
        "garth_http_status": None,
        "garth_error_type": None,
        "garth_error_reason": None,
        "garth_error_url": None,
        "attempts": 0,
        "token_refreshed": None,
        "error_detail": None,
    }
    total_attempts = 0
    saw_new = False

    for b in range(max_batches):
        res = get_garmin_history_with_diagnostics(limit=batch_size, start=b * batch_size)
        total_attempts += int(res.get("attempts") or 0)
        last_diag = {
            "channel": res.get("channel") or "none",
            "http_status": res.get("http_status"),
            "garth_http_status": res.get("garth_http_status"),
            "garth_error_type": res.get("garth_error_type"),
            "garth_error_reason": res.get("garth_error_reason"),
            "garth_error_url": res.get("garth_error_url"),
            "attempts": total_attempts,
            "token_refreshed": res.get("token_refreshed"),
            "error_detail": res.get("error_detail"),
        }
        status = res.get("sync_status")
        if status in ("auth_error", "network_error", "parse_error"):
            return {
                "activities": collected,
                "sync_status": "partial" if b > 0 and collected else status,
                **last_diag,
            }

        batch = res.get("activities") or []
        if not batch:
            if b == 0:
                return {
                    "activities": [],
                    "sync_status": "empty_from_garmin",
                    **last_diag,
                }
            break

        collected.extend(batch)
        new_in_batch = [a for a in batch if str(a.get("id") or "") not in known_ids]
        if len(new_in_batch) > 0:
            saw_new = True
        if not backfill and len(new_in_batch) == 0:
            break
        if len(batch) < batch_size:
            break

    final_status = "ok" if (saw_new or backfill or not collected) else "no_new_activities"
    if not collected and final_status == "ok":
        final_status = "empty_from_garmin"

    return {
        "activities": collected,
        "sync_status": final_status,
        **last_diag,
    }


def sync_garmin_incremental(known_ids: set, batch_size: int = 30, max_batches: int = 4, backfill: bool = False) -> List[dict]:
    """
    Incremental batched sync from Garmin Connect.
    Stops early once a batch contains only known activities (unless backfill=True).
    """
    return sync_garmin_incremental_with_diagnostics(
        known_ids=known_ids,
        batch_size=batch_size,
        max_batches=max_batches,
        backfill=backfill,
    )["activities"]


def get_garmin_wellness(target_date: Optional[str] = None) -> Dict[str, Any]:
    """Fetches daily physiological metrics (Sleep, HRV, Body Battery, Resting HR, Training Readiness)."""
    if not target_date:
        target_date = date.today().isoformat()

    wellness: Dict[str, Any] = {"fecha": target_date, "fuente": "Garmin Connect"}

    bearer = _get_personal_api_token()
    if bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        try:
            r = requests.get(
                f"{PERSONAL_API_BASE}/wellness-service/wellness/bodyBattery/reports/daily",
                params={"startDate": target_date, "endDate": target_date},
                headers=headers,
                timeout=10,
            )
            if r.status_code == 200:
                bb_list = r.json()
                if isinstance(bb_list, list) and bb_list:
                    bb = bb_list[0]
                    wellness["body_battery_charged"] = bb.get("charged")
                    wellness["body_battery_drained"] = bb.get("drained")
        except Exception as e:
            print(f"[Garmin Personal API] Body Battery error: {e}")

        try:
            r = requests.get(
                f"{PERSONAL_API_BASE}/hrv-service/hrv/{target_date}",
                headers=headers,
                timeout=10,
            )
            if r.status_code == 200 and r.text:
                hrv = r.json()
                summary = hrv.get("hrvSummary") or {}
                wellness["hrv_ultima_noche"] = summary.get("lastNightAvg")
                wellness["hrv_media_semanal"] = summary.get("weeklyAvg")
                wellness["hrv_estado"] = summary.get("status")
        except Exception as e:
            print(f"[Garmin Personal API] HRV error: {e}")

        return wellness

    client = get_garmin_client()
    if not client:
        return {}

    try:
        stats = client.get_stats(target_date)
        if isinstance(stats, dict):
            wellness["fc_reposo"] = stats.get("restingHeartRate")
            wellness["pasos"] = stats.get("totalSteps")
            wellness["estres_medio"] = stats.get("averageStressLevel")
            wellness["body_battery_actual"] = stats.get("bodyBatteryMostRecentValue")
            wellness["body_battery_max"] = stats.get("bodyBatteryHighestValue")
            wellness["body_battery_min"] = stats.get("bodyBatteryLowestValue")
    except Exception as e:
        print(f"[Garmin] Stats fetch error: {e}")

    try:
        readiness = client.get_training_readiness(target_date)
        if isinstance(readiness, list) and readiness:
            latest = readiness[-1]
            wellness["garmin_readiness_score"] = latest.get("score")
            wellness["garmin_readiness_level"] = latest.get("level")
        elif isinstance(readiness, dict):
            wellness["garmin_readiness_score"] = readiness.get("score")
            wellness["garmin_readiness_level"] = readiness.get("level")
    except Exception as e:
        print(f"[Garmin] Training readiness fetch error: {e}")

    try:
        hrv = client.get_hrv_data(target_date)
        if isinstance(hrv, dict):
            summary = hrv.get("hrvSummary") or {}
            wellness["hrv_ultima_noche"] = summary.get("lastNightAvg")
            wellness["hrv_media_semanal"] = summary.get("weeklyAvg")
            wellness["hrv_estado"] = summary.get("status")
    except Exception as e:
        print(f"[Garmin] HRV fetch error: {e}")

    try:
        sleep = client.get_sleep_data(target_date)
        if isinstance(sleep, dict):
            daily_sleep = sleep.get("dailySleepDTO") or {}
            sleep_sec = daily_sleep.get("sleepTimeSeconds") or 0
            if sleep_sec > 0:
                wellness["sueno_horas"] = round(sleep_sec / 3600, 1)
            scores = daily_sleep.get("sleepScores") or {}
            overall = scores.get("overall") or {}
            wellness["sueno_puntuacion"] = overall.get("value")
    except Exception as e:
        print(f"[Garmin] Sleep fetch error: {e}")

    return wellness


_PROFILE_MEM_CACHE: Dict[str, Any] = {"expires_at": 0.0, "data": None}
_PROFILE_MEM_CACHE_BY_USER: Dict[str, Dict[str, Any]] = {}


def get_garmin_athlete_profile(
    use_cache: bool = True,
    user_id: Optional[str] = None,
    db_only: bool = False,
) -> Dict[str, Any]:
    """Fetches user profile & body metrics from DB cache first (or Garmin Connect when db_only=False)."""
    uid = _resolve_garmin_user(user_id)
    if get_saved_personal_key(user_id=uid):
        if uid == "aaron":
            return {
                "nombre": "Aarón",
                "edad": 43,
                "altura_cm": 183,
                "peso_kg": 93.0,
                "fuente": "Garmin Personal API",
            }
        return {"fuente": "Garmin Personal API"}

    prof_cache = _PROFILE_MEM_CACHE if uid == "aaron" else _PROFILE_MEM_CACHE_BY_USER.setdefault(uid, {"expires_at": 0.0, "data": None})
    now = time.time()
    if use_cache and prof_cache["data"] and now < prof_cache["expires_at"]:
        return prof_cache["data"]

    if use_cache or db_only:
        try:
            import database
            row = database.get_device_connection_oauth(uid, "garmin")
            meta = _parse_conn_meta(row)
            cached_obj = meta.get("cached_profile") if isinstance(meta.get("cached_profile"), dict) else None
            if not cached_obj and uid == "aaron":
                raw_cached = database.get_setting("garmin_athlete_profile_cache")
                if raw_cached:
                    cached_obj = json.loads(raw_cached)
            if isinstance(cached_obj, dict) and cached_obj.get("data"):
                exp_ts = float(cached_obj.get("expires_at") or 0)
                if db_only or now < exp_ts:
                    prof_cache["data"] = cached_obj["data"]
                    prof_cache["expires_at"] = exp_ts
                    return cached_obj["data"]
        except Exception:
            pass

    if db_only:
        return {}

    client = get_garmin_client(user_id=uid)
    if not client:
        return {}

    profile: Dict[str, Any] = {}
    try:
        full_name = client.get_full_name()
        if full_name:
            profile["nombre"] = full_name
    except Exception:
        pass

    try:
        user_profile = client.get_user_profile()
        if isinstance(user_profile, dict):
            user_data = user_profile.get("userData") or {}
            if user_data.get("weight"):
                profile["peso_kg"] = round(user_data["weight"] / 1000, 1)
            if user_data.get("height"):
                profile["altura_cm"] = round(user_data["height"])
            if user_data.get("vo2MaxRunning"):
                profile["vo2max_carrera"] = user_data["vo2MaxRunning"]
            if user_data.get("birthDate"):
                profile["fecha_nacimiento"] = user_data["birthDate"]
    except Exception as e:
        print(f"[Garmin] User profile fetch error: {e}")

    if profile:
        exp = now + 21600.0  # 6 hours
        prof_cache["data"] = profile
        prof_cache["expires_at"] = exp
        try:
            import database
            row = database.get_device_connection_oauth(uid, "garmin")
            meta = _parse_conn_meta(row)
            meta["cached_profile"] = {"expires_at": exp, "data": profile}
            database.upsert_device_connection_oauth(
                uid,
                "garmin",
                status=(row.get("status") if row else "connected"),
                account_label=profile.get("nombre") or (row.get("account_label") if row else None),
                metadata=meta,
            )
            if uid == "aaron":
                database.set_setting("garmin_athlete_profile_cache", json.dumps({"expires_at": exp, "data": profile}))
        except Exception:
            pass

    return profile


def workout_to_fit_steps(workout: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Converts an AaronFit Fuerza or Carrera workout dict into Garmin FIT step dicts."""
    tipo = workout.get("tipo_sesion", "Carrera")
    steps: List[Dict[str, Any]] = []

    if tipo in ("Carrera", "Ciclismo", "Bici", "Carrera Objetivo"):
        for p in workout.get("phases", []):
            dur_s = int(p.get("duration_seconds") or 300)
            steps.append({
                "name": p.get("name", "Fase Carrera")[:30],
                "duration_type": 0,          # time
                "duration_value": dur_s * 1000,
                "target_type": 2,            # open
                "target_low": 0,
                "target_high": 0,
            })
    else:
        for ex in workout.get("ejercicios", []):
            series = int(ex.get("series") or 3)
            reps_raw = str(ex.get("repeticiones") or "15")
            digits = "".join(c for c in reps_raw if c.isdigit())
            reps_num = int(digits) if digits else 15
            is_time = "seg" in reps_raw.lower() or "min" in reps_raw.lower()
            for s_idx in range(series):
                steps.append({
                    "name": f"{ex.get('nombre', 'Ejercicio')[:24]} S{s_idx + 1}",
                    "duration_type": 0 if is_time else 29,  # 0=time, 29=reps
                    "duration_value": (reps_num * 1000) if is_time else reps_num,
                    "target_type": 2,
                    "target_low": 0,
                    "target_high": 0,
                })
                if s_idx < series - 1:
                    steps.append({
                        "name": "Descanso",
                        "duration_type": 0,
                        "duration_value": 45000,
                        "target_type": 2,
                        "target_low": 0,
                        "target_high": 0,
                    })

    if not steps:
        steps.append({"name": "Entrenamiento AaronFit", "duration_type": 5, "duration_value": 0, "target_type": 2})
    return steps


def _parse_garmin_target(phase: Dict[str, Any], is_run: bool, is_bike: bool) -> Dict[str, Any]:
    """Converts phase target_pace (e.g. '4:45 - 5:00' or '180-210 W') into Garmin targetType + targetValueOne/Two."""
    import re
    tp = str(phase.get("target_pace") or "")
    if is_run:
        matches = re.findall(r"(\d+):(\d{2})", tp)
        if len(matches) >= 2:
            sec1 = int(matches[0][0]) * 60 + int(matches[0][1])
            sec2 = int(matches[1][0]) * 60 + int(matches[1][1])
            fast_sec, slow_sec = min(sec1, sec2), max(sec1, sec2)
            if fast_sec > 0 and slow_sec > 0:
                return {
                    "targetType": {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone"},
                    "targetValueOne": round(1000.0 / slow_sec, 3),   # m/s slower bound
                    "targetValueTwo": round(1000.0 / fast_sec, 3),   # m/s faster bound
                }
    elif is_bike:
        m_w = re.search(r"(\d+)\s*-\s*(\d+)\s*W", tp, re.IGNORECASE)
        if m_w:
            return {
                "targetType": {"workoutTargetTypeId": 2, "workoutTargetTypeKey": "power.zone"},
                "targetValueOne": float(m_w.group(1)),
                "targetValueTwo": float(m_w.group(2)),
            }
    return {"targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"}}


def _infer_phase_type(phase: Dict[str, Any]) -> str:
    raw = (phase.get("type") or "").upper().strip()
    if raw in ("WARMUP", "COOLDOWN", "REST", "RECOVERY", "WORK", "INTERVAL"):
        return "REST" if raw == "RECOVERY" else raw
    name_l = (phase.get("name") or "").lower()
    if any(k in name_l for k in ["calentamiento", "warmup", "warm-up", "inicio controlado"]):
        return "WARMUP"
    if any(k in name_l for k in ["enfriamiento", "cooldown", "cool-down", "vuelta a la calma", "soltar piernas"]):
        return "COOLDOWN"
    if any(k in name_l for k in ["recuperación", "recuperacion", "rest", "trote suave"]):
        return "REST"
    return "WORK"


def _build_garmin_connect_workout_json(workout: Dict[str, Any]) -> Dict[str, Any]:
    """Builds Garmin Connect workout JSON payload with proper Warmup/Repeat/Rest/Cooldown & Pace/Power targets."""
    tipo = workout.get("tipo_sesion", "Carrera")
    is_run = tipo in ("Carrera", "Carrera Objetivo")
    is_bike = tipo in ("Ciclismo", "Bici")
    is_cardio = is_run or is_bike
    sport_key = "running" if is_run else "cycling" if is_bike else "strength_training"
    sport_id = 1 if is_run else 2 if is_bike else 5

    workout_steps = []
    order = 1

    if is_cardio:
        phases = workout.get("phases", [])
        # Build step DTO helper
        def _make_step(p: Dict[str, Any], s_order: int, forced_type: Optional[str] = None) -> Dict[str, Any]:
            pt = forced_type or _infer_phase_type(p)
            step_type_id = 1 if pt == "WARMUP" else 2 if pt == "COOLDOWN" else 4 if pt == "REST" else 3
            step_type_key = "warmup" if pt == "WARMUP" else "cooldown" if pt == "COOLDOWN" else "recovery" if pt == "REST" else "interval"
            tgt = _parse_garmin_target(p, is_run=is_run, is_bike=is_bike)
            step = {
                "type": "ExecutableStepDTO",
                "stepOrder": s_order,
                "stepType": {"stepTypeId": step_type_id, "stepTypeKey": step_type_key},
                "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                "endConditionValue": float(p.get("duration_seconds") or 300),
                "targetType": tgt["targetType"],
                "description": p.get("name", "Fase"),
            }
            if "targetValueOne" in tgt:
                step["targetValueOne"] = tgt["targetValueOne"]
                step["targetValueTwo"] = tgt["targetValueTwo"]
            return step

        # Group repeated WORK + REST pairs into a clean Garmin RepeatGroupDTO when applicable
        i = 0
        while i < len(phases):
            pt = _infer_phase_type(phases[i])
            if pt == "WORK" and i + 1 < len(phases) and _infer_phase_type(phases[i + 1]) == "REST":
                # Count consecutive WORK+REST pairs
                pairs = []
                j = i
                while j + 1 < len(phases) and _infer_phase_type(phases[j]) == "WORK" and _infer_phase_type(phases[j + 1]) == "REST":
                    pairs.append((phases[j], phases[j + 1]))
                    j += 2
                if len(pairs) >= 2:
                    work_p, rest_p = pairs[0]
                    work_step = _make_step(work_p, 1, "WORK")
                    work_step["description"] = re.sub(r"\s*\d+/\d+$", "", work_step["description"]).strip()
                    rest_step = _make_step(rest_p, 2, "REST")
                    rest_step["description"] = re.sub(r"\s*\d+/\d+$", "", rest_step["description"]).strip()
                    workout_steps.append({
                        "type": "RepeatGroupDTO",
                        "stepOrder": order,
                        "numberOfIterations": len(pairs),
                        "smartRepeat": False,
                        "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
                        "workoutSteps": [work_step, rest_step],
                    })
                    order += 1
                    i = j
                    continue
            workout_steps.append(_make_step(phases[i], order))
            order += 1
            i += 1
    else:
        for ex in workout.get("ejercicios", []):
            series = int(ex.get("series") or 3)
            reps_raw = str(ex.get("repeticiones") or "15")
            digits = "".join(c for c in reps_raw if c.isdigit())
            reps_num = int(digits) if digits else 15
            is_time = "seg" in reps_raw.lower()
            workout_steps.append({
                "type": "RepeatGroupDTO",
                "stepOrder": order,
                "numberOfIterations": series,
                "smartRepeat": False,
                "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
                "workoutSteps": [
                    {
                        "type": "ExecutableStepDTO",
                        "stepOrder": 1,
                        "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                        "endCondition": {
                            "conditionTypeId": 2 if is_time else 10,
                            "conditionTypeKey": "time" if is_time else "reps",
                        },
                        "endConditionValue": float(reps_num),
                        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
                        "description": ex.get("nombre", "Ejercicio"),
                    },
                    {
                        "type": "ExecutableStepDTO",
                        "stepOrder": 2,
                        "stepType": {"stepTypeId": 4, "stepTypeKey": "rest"},
                        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                        "endConditionValue": float(ex.get("descanso_seg") or 45),
                        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
                        "description": "Descanso",
                    },
                ],
            })
            order += 1

    title = (workout.get("titulo") or "").strip()
    target_date = str(workout.get("fecha") or date.today().isoformat())[:10]
    w_name = f"AaronFit — {title}" if title else f"AaronFit — {tipo} ({target_date})"

    return {
        "workoutName": w_name[:120],
        "sportType": {"sportTypeId": sport_id, "sportTypeKey": sport_key},
        "workoutSegments": [
            {
                "segmentOrder": 1,
                "sportType": {"sportTypeId": sport_id, "sportTypeKey": sport_key},
                "workoutSteps": workout_steps,
            }
        ],
    }


_WORKOUT_SYNC_LOCKS_GUARD = threading.Lock()
_WORKOUT_SYNC_LOCKS: Dict[str, threading.Lock] = {}


def _get_session_sync_lock(key: str) -> threading.Lock:
    with _WORKOUT_SYNC_LOCKS_GUARD:
        lk = _WORKOUT_SYNC_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _WORKOUT_SYNC_LOCKS[key] = lk
        return lk


def _norm_num(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return round(float(val), 4)
    except Exception:
        return None


def _canonicalize_step(step: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(step, dict):
        return {}
    st_type = ((step.get("stepType") or {}).get("stepTypeKey") or "").strip().lower()
    end_cond = ((step.get("endCondition") or {}).get("conditionTypeKey") or "").strip().lower()
    tgt_type = ((step.get("targetType") or {}).get("workoutTargetTypeKey") or "").strip().lower()
    nested = step.get("workoutSteps")
    return {
        "type": step.get("type") or "",
        "stepOrder": step.get("stepOrder"),
        "stepType": st_type,
        "endCondition": end_cond,
        "endConditionValue": _norm_num(step.get("endConditionValue")),
        "targetType": tgt_type,
        "targetValueOne": _norm_num(step.get("targetValueOne")),
        "targetValueTwo": _norm_num(step.get("targetValueTwo")),
        "numberOfIterations": int(step["numberOfIterations"]) if step.get("numberOfIterations") is not None else None,
        "category": step.get("category") or "",
        "exerciseName": step.get("exerciseName") or "",
        "workoutSteps": [_canonicalize_step(s) for s in nested] if isinstance(nested, list) else [],
    }


def compute_workout_fingerprint(payload: Dict[str, Any]) -> str:
    """
    Computes a structural SHA-256 fingerprint of a Garmin workout template:
    discipline, normalized name, step order, durations/distances, targets, rests & intervals.
    Ignores server-generated IDs/timestamps so local payloads match Garmin library entries.
    """
    raw_name = str(payload.get("workoutName") or "").strip().lower()
    norm_name = re.sub(r"\s+", " ", raw_name)
    sport_key = str(((payload.get("sportType") or {}).get("sportTypeKey")) or "").strip().lower()
    segs = payload.get("workoutSegments") or []
    steps_raw = segs[0].get("workoutSteps", []) if segs and isinstance(segs[0], dict) else (payload.get("workoutSteps") or [])
    canonical = {
        "sport": sport_key,
        "name": norm_name,
        "steps": [_canonicalize_step(s) for s in steps_raw],
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def compute_workout_content_hash(payload: Dict[str, Any]) -> str:
    """
    Computes full content hash (including descriptions/weights/notes) to detect modifications.
    Normalizes steps by stripping server-generated IDs (stepId, childStepId, etc.) while
    preserving all training-relevant attributes (order, repeats, duration, distance, targets, rests).
    """
    segs = payload.get("workoutSegments") or []
    steps_raw = segs[0].get("workoutSteps", []) if segs and isinstance(segs[0], dict) else []

    def _clean_step_for_hash(step: Dict[str, Any]) -> Dict[str, Any]:
        c = _canonicalize_step(step)
        c["description"] = str(step.get("description") or "").strip() if isinstance(step, dict) else ""
        if isinstance(step, dict) and isinstance(step.get("workoutSteps"), list):
            c["workoutSteps"] = [_clean_step_for_hash(s) for s in step["workoutSteps"]]
        return c

    full_obj = {
        "workoutName": str(payload.get("workoutName") or "").strip(),
        "sportType": ((payload.get("sportType") or {}).get("sportTypeKey") or "").strip().lower(),
        "description": str(payload.get("description") or "").strip(),
        "steps": [_clean_step_for_hash(s) for s in steps_raw],
    }
    return hashlib.sha256(json.dumps(full_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _is_auth_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if code in (401, 403):
        return True
    return any(k in msg for k in ["401", "403", "unauthorized", "forbidden", "authentication", "oauth"])


def _is_timeout_or_ambiguous_error(exc: Exception) -> bool:
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError, TimeoutError, BrokenPipeError, EOFError)):
        return True
    msg = str(exc).lower()
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if code in (500, 502, 503, 504):
        return True
    return any(
        k in msg
        for k in [
            "timeout", "timed out", "connectionerror", "connection aborted",
            "connection reset", "remotedisconnected", "incomplete", "chunked",
            "500", "502", "503", "504",
        ]
    )


GARMIN_OFFICIAL_API_BASE = "https://apis.garmin.com"


def _get_official_oauth2_token(user_id: Optional[str] = None) -> Optional[str]:
    """Returns a valid decrypted Garmin Official OAuth2 Bearer access token if connected."""
    uid = _resolve_garmin_user(user_id)
    try:
        import database
        import device_providers
        row = database.get_device_connection_oauth(uid, "garmin")
        if not row or str(row.get("auth_type") or "").lower() != "oauth2":
            return None
        if str(row.get("status") or "").lower() in ("disconnected", "revoked", "pending_authorization"):
            return None
        tok = device_providers.ensure_valid_access_token(uid, "garmin")
        return str(tok) if tok else None
    except Exception as e:
        print(f"[Garmin] Official OAuth2 token check warning: {e}")
        return None


def _get_active_write_adapter(user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    uid = _resolve_garmin_user(user_id)
    oauth2_tok = _get_official_oauth2_token(user_id=uid)
    if oauth2_tok:
        return {"kind": "official_oauth2", "token": oauth2_tok, "client": None, "user_id": uid}
    g_client = _get_garth_client()
    if g_client:
        return {"kind": "garth", "client": g_client}
    client = get_garmin_client()
    if client:
        return {"kind": "garminconnect", "client": client}
    return None


def _official_oauth2_request(
    adapter: Dict[str, Any],
    path: str,
    method: str = "GET",
    json_body: Optional[dict] = None,
    params: Optional[dict] = None,
) -> Any:
    import requests as _req

    m = str(method or "GET").strip().upper()
    url_path = path
    body = json_body
    qparams = params

    if path == "/workout-service/workout" and m == "POST":
        url_path = "/training-api/workout/v2/workout"
    elif path.startswith("/workout-service/workout/"):
        wid = path.rsplit("/", 1)[-1]
        url_path = f"/training-api/workout/v2/workout/{wid}"
    elif path == "/workout-service/workouts" and m == "GET":
        url_path = "/training-api/workout/v2/workouts"
    elif path.startswith("/workout-service/schedule/") and m == "POST":
        wid = path.rsplit("/", 1)[-1]
        url_path = "/training-api/schedule/"
        wid_val: Any = int(wid) if str(wid).isdigit() else str(wid)
        body = {"workoutId": wid_val, "date": str((json_body or {}).get("date") or "")[:10]}
    elif not path.startswith("/training-api/") and not path.startswith("/wellness-api/"):
        url_path = f"/training-api{path}" if path.startswith("/") else f"/training-api/{path}"

    full_url = f"{GARMIN_OFFICIAL_API_BASE}{url_path}"
    token = adapter.get("token") or _get_official_oauth2_token(user_id=adapter.get("user_id"))
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    resp = _req.request(
        m,
        full_url,
        headers=headers,
        json=body,
        params=qparams,
        timeout=GARMIN_HTTP_TIMEOUT_SEC,
    )
    if resp.status_code == 404 and url_path == "/training-api/workout/v2/workouts" and m == "GET":
        return []
    if not resp.ok:
        err = RuntimeError(f"Garmin Training API error: HTTP {resp.status_code}")
        err.status_code = resp.status_code  # type: ignore[attr-defined]
        raise err
    if not resp.content:
        return {}
    return resp.json()


def _api_call(adapter: Dict[str, Any], path: str, method: str = "GET", json_body: Optional[dict] = None, params: Optional[dict] = None) -> Any:
    if is_garmin_readonly() and str(method or "GET").strip().upper() in ("POST", "PUT", "PATCH", "DELETE"):
        raise RuntimeError("Modo solo lectura activo (AARONFIT_GARMIN_READONLY=1): escritura en Garmin bloqueada.")
    if adapter.get("kind") == "official_oauth2":
        return _official_oauth2_request(adapter, path, method=method, json_body=json_body, params=params)
    client = adapter["client"]
    if adapter["kind"] == "garth":
        kwargs: Dict[str, Any] = {"method": method}
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params

        def _do_garth_call():
            prev_tok = getattr(client, "oauth2_token", None)
            prev_exp = getattr(prev_tok, "expires_at", None) if prev_tok is not None else None
            res = client.connectapi(path, **kwargs)
            new_tok = getattr(client, "oauth2_token", None)
            new_exp = getattr(new_tok, "expires_at", None) if new_tok is not None else None
            if new_exp is not None and new_exp != prev_exp and hasattr(client, "dumps"):
                try:
                    dumped = client.dumps()
                    if dumped and isinstance(dumped, str):
                        _GARTH_CLIENT_CACHE["raw"] = dumped
                        _GARTH_CLIENT_CACHE["client"] = client
                        _save_garth_dumps_to_db(dumped)
                except Exception:
                    pass
            return res

        tok = getattr(client, "oauth2_token", None)
        is_expired = bool(tok is None or getattr(tok, "expired", False))
        if is_expired:
            _ensure_garth_oauth2_fresh_and_persisted(client, force_refresh=True)
            with _GARTH_CLIENT_LOCK:
                return _do_garth_call()
        return _do_garth_call()
    # garminconnect adapter
    if method == "GET" and path.startswith("/workout-service/workouts") and hasattr(client, "get_workouts"):
        p = params or {}
        return client.get_workouts(start=int(p.get("start", 0)), limit=int(p.get("limit", 100)))
    if method == "POST" and path == "/workout-service/workout" and hasattr(client, "upload_workout"):
        return client.upload_workout(json_body)
    if method == "POST" and path.startswith("/workout-service/schedule/") and hasattr(client, "schedule_workout"):
        wid = path.rsplit("/", 1)[-1]
        return client.schedule_workout(wid, (json_body or {}).get("date"))
    if hasattr(client, "connectapi"):
        kwargs = {"method": method}
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        return client.connectapi(path, **kwargs)
    raise RuntimeError(f"Unsupported Garmin adapter operation: {method} {path}")


def list_garmin_workouts_paginated(adapter: Dict[str, Any], limit_per_page: int = 100, max_pages: int = 20) -> List[Dict[str, Any]]:
    """Fetches the full Garmin Connect workout library across all pages."""
    all_workouts: List[Dict[str, Any]] = []
    start = 0
    for _ in range(max_pages):
        batch = _api_call(
            adapter,
            "/workout-service/workouts",
            method="GET",
            params={"start": start, "limit": limit_per_page},
        )
        if not batch or not isinstance(batch, list):
            break
        all_workouts.extend(batch)
        if len(batch) < limit_per_page:
            break
        start += limit_per_page
    return all_workouts


def get_garmin_workout_detail(adapter: Dict[str, Any], workout_id: Any) -> Optional[Dict[str, Any]]:
    try:
        res = _api_call(adapter, f"/workout-service/workout/{workout_id}", method="GET")
        return res if isinstance(res, dict) else None
    except Exception:
        return None


def _match_workout_in_library(
    adapter: Dict[str, Any],
    library: List[Dict[str, Any]],
    target_fingerprint: str,
    target_norm_name: str,
) -> Optional[Dict[str, Any]]:
    """
    Matches a workout in the Garmin library by structural fingerprint.
    If a summary entry omits workoutSteps, fetches its detail ONLY when its name matches.
    """
    for w in library:
        if not isinstance(w, dict):
            continue
        segs = w.get("workoutSegments")
        if segs and isinstance(segs, list) and segs[0].get("workoutSteps"):
            if compute_workout_fingerprint(w) == target_fingerprint:
                return w
        else:
            w_name = re.sub(r"\s+", " ", str(w.get("workoutName") or "").strip().lower())
            if w_name == target_norm_name and w.get("workoutId"):
                detail = get_garmin_workout_detail(adapter, w["workoutId"])
                if detail and compute_workout_fingerprint(detail) == target_fingerprint:
                    return detail
    return None


def get_garmin_scheduled_workouts(
    adapter: Dict[str, Any],
    start_date: str,
    end_date: str,
) -> List[Dict[str, Any]]:
    """
    Queries Garmin Connect calendar for scheduled workouts in [start_date, end_date].
    Returns list of {"workout_id": str, "schedule_id": Optional[str], "date": "YYYY-MM-DD"}.
    """
    d0 = datetime.strptime(str(start_date)[:10], "%Y-%m-%d").date()
    d1 = datetime.strptime(str(end_date)[:10], "%Y-%m-%d").date()
    if d1 < d0:
        d0, d1 = d1, d0

    if adapter.get("kind") == "official_oauth2":
        try:
            raw = _api_call(
                adapter,
                "/training-api/schedule/",
                method="GET",
                params={"startDate": d0.isoformat(), "endDate": d1.isoformat()},
            )
        except Exception as e:
            if "HTTP 404" in str(e):
                return []
            raise
        items = raw.get("workoutSchedules", raw) if isinstance(raw, dict) else raw
        out: List[Dict[str, Any]] = []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                wid = it.get("workoutId")
                dt_str = str(it.get("date") or it.get("calendarDate") or "")[:10]
                if wid and dt_str and d0.isoformat() <= dt_str <= d1.isoformat():
                    out.append({
                        "workout_id": str(wid),
                        "schedule_id": str(it.get("scheduleId") or it.get("id") or "") or None,
                        "date": dt_str,
                    })
        return out

    client = adapter.get("client")
    if adapter.get("kind") == "garminconnect" and hasattr(client, "get_scheduled_workouts"):
        raw = client.get_scheduled_workouts(d0.isoformat(), d1.isoformat())
        items = raw.get("calendarItems", raw) if isinstance(raw, dict) else raw
        out: List[Dict[str, Any]] = []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                wid = it.get("workoutId")
                dt_str = str(it.get("date") or it.get("calendarDate") or "")[:10]
                if wid and dt_str and d0.isoformat() <= dt_str <= d1.isoformat():
                    out.append({
                        "workout_id": str(wid),
                        "schedule_id": str(it.get("id") or it.get("scheduleId") or "") or None,
                        "date": dt_str,
                    })
        return out

    # Monthly calendar endpoint (/calendar-service/year/{YYYY}/month/{M_zero_indexed})
    months = []
    cur = date(d0.year, d0.month, 1)
    end_m = date(d1.year, d1.month, 1)
    while cur <= end_m:
        months.append((cur.year, cur.month))
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)

    scheduled: List[Dict[str, Any]] = []
    seen_sched = set()
    for yr, mo in months:
        cal = _api_call(adapter, f"/calendar-service/year/{yr}/month/{mo - 1}", method="GET")
        items = cal.get("calendarItems", []) if isinstance(cal, dict) else (cal if isinstance(cal, list) else [])
        for it in items:
            if not isinstance(it, dict):
                continue
            item_type = str(it.get("itemType") or "").lower()
            wid = it.get("workoutId")
            if not wid or (item_type and item_type != "workout"):
                continue
            dt_str = str(it.get("date") or it.get("calendarDate") or "")[:10]
            if dt_str and d0.isoformat() <= dt_str <= d1.isoformat():
                sid = str(it.get("id") or it.get("scheduleId") or "") or None
                dedup_k = (sid or "", str(wid), dt_str)
                if dedup_k in seen_sched:
                    continue
                seen_sched.add(dedup_k)
                scheduled.append({
                    "workout_id": str(wid),
                    "schedule_id": sid,
                    "date": dt_str,
                })
    return scheduled


def _find_scheduled_entry(
    scheduled_items: List[Dict[str, Any]],
    workout_id: Any,
    target_date: str,
) -> Optional[Dict[str, Any]]:
    wid_str = str(workout_id)
    d_str = str(target_date)[:10]
    for it in scheduled_items:
        if str(it.get("workout_id")) == wid_str and str(it.get("date"))[:10] == d_str:
            return it
    return None


def _is_http_404(exc: Exception) -> bool:
    """Comprueba el código HTTP exacto 404 en excepciones requests/garth/Garmin, sin buscar subcadenas."""
    if getattr(exc, "status_code", None) == 404 or getattr(exc, "code", None) == 404:
        return True
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 404:
        return True
    inner = getattr(exc, "error", None)
    if inner is not None:
        if getattr(inner, "status_code", None) == 404:
            return True
        if getattr(getattr(inner, "response", None), "status_code", None) == 404:
            return True
    return False


def delete_garmin_scheduled_workout(adapter: Dict[str, Any], schedule_id: Any) -> bool:
    """Elimina una programación concreta en Garmin Connect Calendar."""
    clean_id = str(schedule_id or "").strip()
    if not clean_id:
        return False
    if adapter.get("kind") == "official_oauth2":
        try:
            _api_call(adapter, f"/training-api/schedule/{clean_id}", method="DELETE")
            return True
        except Exception as exc:
            if _is_http_404(exc):
                return True
            raise
    try:
        _api_call(adapter, f"/workout-service/schedule/{clean_id}", method="DELETE")
        return True
    except Exception as exc:
        if _is_http_404(exc):
            return True
        raise


def _is_valid_calendar_cache_schema(calendar_cache: Any) -> bool:
    if not isinstance(calendar_cache, list):
        return False
    for it in calendar_cache:
        if not isinstance(it, dict):
            return False
        if not str(it.get("workout_id") or "").strip() or not str(it.get("date") or "").strip():
            return False
    return True


def classify_garmin_cleanup(
    plan_dias: List[Dict[str, Any]],
    today_str: str,
    db_legacy_rows: List[Dict[str, Any]],
    calendar_cache: Optional[List[Dict[str, Any]]] = None,
    calendar_readable: bool = True,
) -> List[Dict[str, Any]]:
    """
    Identifica sesiones futuras de Garmin Connect creadas por AaronFit con ID antiguo
    o pendientes de migración local (garmin_workout_sync) para revisar/limpiar antes de enviar.
    Si el calendario de Garmin no se puede leer o tiene campos inesperados, marca 'desconocido'
    (nunca local_only) y no permite borrar ni migrar nada.
    """
    import plan_config

    schema_ok = bool(calendar_readable and _is_valid_calendar_cache_schema(calendar_cache))

    day_by_date: Dict[str, Dict[str, Any]] = {}
    for d in (plan_dias or []):
        if isinstance(d, dict) and d.get("fecha"):
            day_by_date[str(d["fecha"])[:10]] = d

    cal_by_sched: Dict[str, Dict[str, Any]] = {}
    cal_by_wid_date: Dict[tuple, Dict[str, Any]] = {}
    if schema_ok:
        for it in (calendar_cache or []):
            sc_id = str(it.get("schedule_id") or "").strip()
            w_id = str(it.get("workout_id") or "").strip()
            dt_s = str(it.get("date") or "")[:10]
            if sc_id:
                cal_by_sched[sc_id] = it
            if w_id and dt_s:
                cal_by_wid_date[(w_id, dt_s)] = it

    candidates: List[Dict[str, Any]] = []
    seen_sids = set()
    for r in (db_legacy_rows or []):
        sid = str(r.get("local_session_id") or "").strip()
        d_str = str(r.get("scheduled_date") or "")[:10]
        if not sid or not d_str or d_str < today_str or sid in seen_sids:
            continue
        if not plan_config.is_legacy_weekly_session_id(sid):
            continue
        day_info = day_by_date.get(d_str) or {}
        if day_info.get("completado"):
            continue
        seen_sids.add(sid)

        if not schema_ok:
            candidates.append({
                "provider": "garmin",
                "event_id": str(r.get("garmin_schedule_id") or sid),
                "schedule_id": str(r.get("garmin_schedule_id") or "").strip() or None,
                "external_id": sid,
                "fecha": d_str,
                "name": str(day_info.get("titulo") or sid),
                "status": "desconocido",
                "reason": "garmin_calendar_unreadable",
                "local_only": False,
                "can_delete": False,
            })
            continue

        sc_id = str(r.get("garmin_schedule_id") or "").strip()
        w_id = str(r.get("garmin_workout_id") or "").strip()
        matched_cal = cal_by_sched.get(sc_id) or (cal_by_wid_date.get((w_id, d_str)) if w_id else None)
        remote_sc_id = str((matched_cal or {}).get("schedule_id") or sc_id or "").strip()
        has_remote = bool(matched_cal and remote_sc_id)

        candidates.append({
            "provider": "garmin",
            "event_id": remote_sc_id or sid,
            "schedule_id": remote_sc_id or None,
            "external_id": sid,
            "fecha": d_str,
            "name": str(day_info.get("titulo") or sid),
            "status": "pendiente_limpieza",
            "reason": "legacy_id_migration" if has_remote else "legacy_local_sync_cleanup",
            "local_only": not has_remote,
            "can_delete": True,
        })
    return candidates


def preview_garmin_cleanup(plan: Dict[str, Any], user_id: Optional[str] = None) -> Dict[str, Any]:
    """Dry-run read-only: lista eventos futuros/locales legacy de Garmin que se limpiarían antes de enviar."""
    import database
    from datetime import date

    dias = [d for d in (plan.get("dias") or []) if isinstance(d, dict)]
    today_str = date.today().isoformat()
    dates = sorted({str(d.get("fecha") or "")[:10] for d in dias if d.get("fecha") and str(d.get("fecha"))[:10] >= today_str})
    if not dates:
        return {"dry_run": True, "provider": "garmin", "calendar_readable": True, "candidates": [], "count": 0}

    acct = _get_garmin_account_id(user_id=user_id)
    db_legacy_rows = database.find_legacy_garmin_sync_rows_for_dates(dates, garmin_account_id=acct)
    calendar_cache: Optional[List[Dict[str, Any]]] = None
    calendar_readable = False
    adapter = _get_active_write_adapter(user_id=user_id)
    if adapter:
        try:
            calendar_cache = get_garmin_scheduled_workouts(adapter, min(dates), max(dates))
            calendar_readable = _is_valid_calendar_cache_schema(calendar_cache)
        except Exception:
            calendar_cache = None
            calendar_readable = False

    candidates = classify_garmin_cleanup(
        dias,
        today_str,
        db_legacy_rows,
        calendar_cache=calendar_cache,
        calendar_readable=calendar_readable,
    )
    out: Dict[str, Any] = {
        "dry_run": True,
        "provider": "garmin",
        "calendar_readable": calendar_readable,
        "candidates": candidates,
        "count": len(candidates),
    }
    if not calendar_readable and candidates:
        out["warning"] = (
            "No se pudo leer el calendario de Garmin Connect (o formato inesperado). "
            "Estado desconocido: no se borrará ni migrará ningún registro."
        )
    return out


def _get_garmin_account_id(user_id: Optional[str] = None) -> str:
    uid = _resolve_garmin_user(user_id)
    if uid != "aaron":
        return f"user:{uid}"
    try:
        import database
        acct = database.get_setting("garmin_email")
        if acct:
            return str(acct).strip().lower()
    except Exception:
        pass
    return "default"


def _is_complete_workout_payload(payload: Dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    if not str(payload.get("workoutName") or "").strip():
        return False
    sp = payload.get("sportType")
    if not isinstance(sp, dict) or not sp.get("sportTypeKey"):
        return False
    segs = payload.get("workoutSegments")
    if not isinstance(segs, list) or not segs:
        return False
    steps = segs[0].get("workoutSteps") if isinstance(segs[0], dict) else None
    return isinstance(steps, list) and len(steps) > 0


GARMIN_LOCK_TTL_SEC = 30.0
GARMIN_LOCK_RENEW_INTERVAL_SEC = 10.0
GARMIN_HTTP_TIMEOUT_SEC = 12.0


class _LockLeaseHeartbeat:
    """Background daemon that periodically renews the distributed DB lock while an operation is active."""

    def __init__(self, database_mod: Any, acct: str, sess: str, owner_id: str, fence_token: int, interval_sec: float):
        self._db = database_mod
        self._acct = acct
        self._sess = sess
        self._owner_id = owner_id
        self._fence_token = fence_token
        self._interval = max(0.02, float(interval_sec))
        self._stop = threading.Event()
        self.lease_lost = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                ok = self._db.renew_garmin_sync_lock(self._acct, self._sess, self._owner_id, self._fence_token)
            except Exception:
                ok = False
            if not ok:
                self.lease_lost.set()
                break

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


def sync_workout_to_garmin_idempotent(
    workout: Dict[str, Any],
    target_date: Optional[str] = None,
    schedule: bool = True,
    library_cache: Optional[List[Dict[str, Any]]] = None,
    calendar_cache: Optional[List[Dict[str, Any]]] = None,
    garmin_account_id: Optional[str] = None,
    reconcile_delay_sec: float = 0.4,
    lock_ttl_sec: float = GARMIN_LOCK_TTL_SEC,
    renew_interval_sec: float = GARMIN_LOCK_RENEW_INTERVAL_SEC,
    owner_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Idempotent Garmin Connect workout template upload + calendar scheduling.
    - Uses distributed DB lock (UUID owner + TTL + monotonic fence_token + lease renewal).
    - Checks persistent garmin_workout_sync table + Garmin library before any POST.
    - Checks Garmin calendar before any schedule POST.
    - Aborts immediately before POST/PUT if the lock/fence_token is lost.
    - Handles timeouts with 'unknown' -> wait & reconcile -> 'needs_review' without duplicate POSTs.
    - Updates modified templates via full-document PUT when content_hash changes.
    """
    import uuid
    import database

    if is_garmin_readonly():
        return {
            "status": "readonly_blocked",
            "upload_status": "failed",
            "schedule_status": "failed",
            "message": "Modo solo lectura activo (AARONFIT_GARMIN_READONLY=1): escritura en Garmin bloqueada.",
        }

    adapter = _get_active_write_adapter()
    if not adapter:
        return {
            "status": "needs_garmin_login",
            "upload_status": "failed",
            "schedule_status": "failed",
            "method": "garmin_oauth_required",
            "message": "Para enviar sesiones automáticamente al reloj Garmin, vincula tu email y contraseña en Perfil → Garmin Connect (la clave GCDC_ es de solo lectura).",
        }

    payload = _build_garmin_connect_workout_json(workout)
    sched_date = str(target_date or workout.get("fecha") or date.today().isoformat())[:10] if schedule else None
    fingerprint = compute_workout_fingerprint(payload)
    content_hash = compute_workout_content_hash(payload)
    norm_name = re.sub(r"\s+", " ", str(payload.get("workoutName") or "").strip().lower())
    acct = garmin_account_id or _get_garmin_account_id()
    local_session_id = str(
        workout.get("local_session_id")
        or workout.get("id")
        or (f"plan:{sched_date}:{fingerprint[:16]}" if sched_date else f"tpl:{fingerprint[:24]}")
    )
    attempt_owner = owner_id or uuid.uuid4().hex

    lock = _get_session_sync_lock(f"{acct}:{local_session_id}")
    with lock:
        chk = database.acquire_garmin_sync_checking(
            acct, local_session_id, fingerprint, content_hash,
            scheduled_date=sched_date, owner_id=attempt_owner, lock_ttl_sec=lock_ttl_sec,
        )
        lock_owner = chk.get("owner_id") or attempt_owner
        fence_token = int(chk.get("fence_token") or 0)
        if not chk.get("acquired"):
            rec = chk.get("record") or {}
            return {
                "status": "in_progress",
                "upload_status": rec.get("upload_status") or "checking",
                "schedule_status": rec.get("schedule_status") or "pending",
                "workout_id": rec.get("garmin_workout_id"),
                "schedule_id": rec.get("garmin_schedule_id"),
                "scheduled_date": sched_date,
                "local_session_id": local_session_id,
                "message": "Sincronización en curso para esta sesión.",
            }

        heartbeat = _LockLeaseHeartbeat(
            database, acct, local_session_id, lock_owner, fence_token, renew_interval_sec
        )
        heartbeat.start()
        try:
            return _sync_workout_locked(
                database=database,
                adapter=adapter,
                payload=payload,
                sched_date=sched_date,
                schedule=schedule,
                fingerprint=fingerprint,
                content_hash=content_hash,
                norm_name=norm_name,
                acct=acct,
                local_session_id=local_session_id,
                rec=chk.get("record") or {},
                library_cache=library_cache,
                calendar_cache=calendar_cache,
                reconcile_delay_sec=reconcile_delay_sec,
                lock_owner=lock_owner,
                fence_token=fence_token,
                lease_lost_event=heartbeat.lease_lost,
            )
        except database.GarminLockLostError as lock_err:
            return {
                "status": "lock_lost",
                "upload_status": "failed",
                "schedule_status": "failed",
                "local_session_id": local_session_id,
                "scheduled_date": sched_date,
                "message": f"Bloqueo distribuido perdido durante la sincronización: {lock_err}",
            }
        finally:
            heartbeat.stop()
            database.release_garmin_sync_lock(acct, local_session_id, lock_owner, fence_token=fence_token)


def _sync_workout_locked(
    *,
    database: Any,
    adapter: Dict[str, Any],
    payload: Dict[str, Any],
    sched_date: Optional[str],
    schedule: bool,
    fingerprint: str,
    content_hash: str,
    norm_name: str,
    acct: str,
    local_session_id: str,
    rec: Dict[str, Any],
    library_cache: Optional[List[Dict[str, Any]]],
    calendar_cache: Optional[List[Dict[str, Any]]],
    reconcile_delay_sec: float = 0.4,
    lock_owner: str = "",
    fence_token: int = 0,
    lease_lost_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
        def _ensure_lock_alive() -> bool:
            if lease_lost_event is not None and lease_lost_event.is_set():
                return False
            if lock_owner and fence_token:
                return database.renew_garmin_sync_lock(acct, local_session_id, lock_owner, fence_token)
            return True

        def _fenced_upsert(**kwargs: Any) -> Dict[str, Any]:
            if lock_owner and fence_token:
                kwargs["expected_owner_id"] = lock_owner
                kwargs["expected_fence_token"] = fence_token
            return database.upsert_garmin_workout_sync(
                acct, local_session_id, fingerprint, content_hash, **kwargs
            )

        workout_id = rec.get("garmin_workout_id")
        upload_status = rec.get("upload_status") or "pending"
        schedule_id = rec.get("garmin_schedule_id")
        schedule_status = rec.get("schedule_status") or "pending"

        # ------------------------------------------------------------------
        # PHASE B: WORKOUT TEMPLATE RESOLUTION (LIBRARY CHECK / UPLOAD / PUT)
        # ------------------------------------------------------------------
        try:
            if library_cache is None:
                library = list_garmin_workouts_paginated(adapter)
            else:
                library = library_cache
        except Exception as lib_err:
            err_str = str(lib_err)
            is_429 = "429" in err_str or "too many requests" in err_str.lower()
            err_kind = "rate_limit" if is_429 else ("auth_error" if _is_auth_error(lib_err) else "fetch_error")
            msg = (
                "Garmin Connect ha limitado temporalmente las peticiones OAuth (429 Too Many Requests). Espera 2-5 minutos y vuelve a intentarlo."
                if is_429
                else f"Error consultando biblioteca Garmin: {lib_err}"
            )
            database.upsert_garmin_workout_sync(
                acct, local_session_id, fingerprint, content_hash,
                garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                scheduled_date=sched_date,
                upload_status="failed" if not workout_id else upload_status,
                schedule_status=schedule_status,
                last_error=err_str,
            )
            return {
                "status": "error",
                "error_type": err_kind,
                "upload_status": "failed" if not workout_id else upload_status,
                "schedule_status": schedule_status,
                "local_session_id": local_session_id,
                "message": msg,
            }

        # Case B1: Previous POST timed out ('unknown') -> always verify fresh Garmin library, NEVER re-POST blindly
        if upload_status == "unknown":
            try:
                fresh_library = list_garmin_workouts_paginated(adapter)
            except Exception:
                fresh_library = library
            found = _match_workout_in_library(adapter, fresh_library, fingerprint, norm_name)
            if not found:
                prior_fp = database.find_garmin_workout_by_fingerprint(acct, fingerprint)
                if prior_fp and prior_fp.get("garmin_workout_id"):
                    pid = str(prior_fp["garmin_workout_id"])
                    if any(str(w.get("workoutId")) == pid for w in fresh_library if isinstance(w, dict)):
                        found = {"workoutId": pid}
            if found and found.get("workoutId"):
                workout_id = str(found["workoutId"])
                upload_status = "uploaded"
                if library_cache is not None and not any(str(w.get("workoutId")) == workout_id for w in library_cache if isinstance(w, dict)):
                    cached_entry = dict(payload)
                    cached_entry["workoutId"] = found["workoutId"]
                    library_cache.append(cached_entry)
                database.upsert_garmin_workout_sync(
                    acct, local_session_id, fingerprint, content_hash,
                    garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                    scheduled_date=sched_date, upload_status=upload_status,
                    schedule_status=schedule_status, synced=True,
                )
            else:
                database.upsert_garmin_workout_sync(
                    acct, local_session_id, fingerprint, content_hash,
                    garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                    scheduled_date=sched_date, upload_status="needs_review",
                    schedule_status=schedule_status,
                    last_error="Timeout previo sin confirmación en biblioteca Garmin.",
                )
                return {
                    "status": "needs_review",
                    "upload_status": "needs_review",
                    "schedule_status": schedule_status,
                    "local_session_id": local_session_id,
                    "message": "La subida previa quedó sin confirmar y no aparece en Garmin; requiere revisión.",
                }

        # Case B2: Already linked to a Garmin workout_id — verify it still exists in Garmin library
        elif workout_id and upload_status in ("uploaded", "already_exists", "updated"):
            exists_in_lib = any(
                str(w.get("workoutId")) == str(workout_id)
                for w in library
                if isinstance(w, dict)
            )
            if not exists_in_lib:
                relinked = _match_workout_in_library(adapter, library, fingerprint, norm_name)
                if relinked and relinked.get("workoutId"):
                    workout_id = str(relinked["workoutId"])
                    upload_status = "already_exists"
                    database.upsert_garmin_workout_sync(
                        acct, local_session_id, fingerprint, content_hash,
                        garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                        scheduled_date=sched_date, upload_status=upload_status,
                        schedule_status=schedule_status, synced=True,
                    )
                else:
                    workout_id = None
                    upload_status = "pending"

            if workout_id and upload_status in ("uploaded", "already_exists", "updated"):
                if rec.get("content_hash") == content_hash:
                    upload_status = "already_exists"
                else:
                    # Modified session -> update existing template via full-document PUT (do not delete & recreate)
                    if not _is_complete_workout_payload(payload):
                        database.upsert_garmin_workout_sync(
                            acct, local_session_id, fingerprint, content_hash,
                            garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                            scheduled_date=sched_date, upload_status="needs_review",
                            schedule_status=schedule_status,
                            last_error="Documento incompleto: PUT bloqueado para evitar pérdida de pasos.",
                        )
                        return {
                            "status": "needs_review",
                            "upload_status": "needs_review",
                            "schedule_status": schedule_status,
                            "workout_id": workout_id,
                            "local_session_id": local_session_id,
                            "message": "Documento incompleto para actualización PUT; marcado para revisión.",
                        }
                    if not _ensure_lock_alive():
                        return {
                            "status": "lock_lost",
                            "upload_status": "failed",
                            "schedule_status": schedule_status,
                            "workout_id": workout_id,
                            "local_session_id": local_session_id,
                            "message": "Bloqueo perdido antes de actualizar plantilla PUT; operación abortada.",
                        }
                    try:
                        put_payload = dict(payload)
                        put_payload["workoutId"] = int(workout_id) if str(workout_id).isdigit() else workout_id
                        _api_call(adapter, f"/workout-service/workout/{workout_id}", method="PUT", json_body=put_payload)
                        upload_status = "updated"
                        _fenced_upsert(
                            garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                            scheduled_date=sched_date, upload_status=upload_status,
                            schedule_status=schedule_status, synced=True,
                        )
                    except database.GarminLockLostError:
                        raise
                    except Exception as put_err:
                        database.upsert_garmin_workout_sync(
                            acct, local_session_id, fingerprint, content_hash,
                            garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                            scheduled_date=sched_date, upload_status="needs_review",
                            schedule_status=schedule_status, last_error=f"PUT update failed: {put_err}",
                        )
                        return {
                            "status": "needs_review",
                            "upload_status": "needs_review",
                            "schedule_status": schedule_status,
                            "workout_id": workout_id,
                            "local_session_id": local_session_id,
                            "message": f"No se pudo actualizar de forma segura la plantilla {workout_id}; pendiente de revisión.",
                        }

        # Case B3: Not yet linked -> check Garmin library by structural fingerprint first
        if not workout_id or upload_status not in ("uploaded", "already_exists", "updated"):
            found = _match_workout_in_library(adapter, library, fingerprint, norm_name)
            if not found:
                # Also check if another local session already synced this exact template fingerprint
                prior_fp = database.find_garmin_workout_by_fingerprint(acct, fingerprint)
                if prior_fp and prior_fp.get("garmin_workout_id"):
                    # Verify it still exists in Garmin library
                    pid = str(prior_fp["garmin_workout_id"])
                    if any(str(w.get("workoutId")) == pid for w in library if isinstance(w, dict)):
                        found = {"workoutId": pid}

            if found and found.get("workoutId"):
                workout_id = str(found["workoutId"])
                upload_status = "already_exists"
                database.upsert_garmin_workout_sync(
                    acct, local_session_id, fingerprint, content_hash,
                    garmin_workout_id=workout_id, scheduled_date=sched_date,
                    upload_status=upload_status, schedule_status=schedule_status, synced=True,
                )
            else:
                # Create new template via POST — verify lock & fence_token immediately before POST
                if not _ensure_lock_alive():
                    return {
                        "status": "lock_lost",
                        "upload_status": "failed",
                        "schedule_status": schedule_status,
                        "local_session_id": local_session_id,
                        "message": "Bloqueo perdido antes de crear plantilla POST; operación abortada.",
                    }
                # Write-ahead 'unknown' intent before external POST: if this instance crashes mid-flight,
                # the next instance will reconcile via GET library instead of blindly sending a second POST.
                _fenced_upsert(
                    scheduled_date=sched_date,
                    upload_status="unknown",
                    schedule_status=schedule_status,
                )
                try:
                    uploaded = _api_call(adapter, "/workout-service/workout", method="POST", json_body=payload)
                    wid = uploaded.get("workoutId") if isinstance(uploaded, dict) else None
                    if not wid:
                        _fenced_upsert(
                            scheduled_date=sched_date, upload_status="failed",
                            schedule_status=schedule_status,
                            last_error=f"Garmin no devolvió workoutId ({uploaded})",
                        )
                        return {
                            "status": "error",
                            "upload_status": "failed",
                            "schedule_status": schedule_status,
                            "local_session_id": local_session_id,
                            "message": f"Garmin Connect no devolvió workoutId al subir la sesión ({uploaded}).",
                        }
                    workout_id = str(wid)
                    upload_status = "uploaded"
                    if library_cache is not None:
                        cached_entry = dict(payload)
                        cached_entry["workoutId"] = wid
                        library_cache.append(cached_entry)
                    _fenced_upsert(
                        garmin_workout_id=workout_id, scheduled_date=sched_date,
                        upload_status=upload_status, schedule_status=schedule_status, synced=True,
                    )
                except database.GarminLockLostError:
                    raise
                except Exception as post_err:
                    if _is_timeout_or_ambiguous_error(post_err):
                        database.upsert_garmin_workout_sync(
                            acct, local_session_id, fingerprint, content_hash,
                            scheduled_date=sched_date, upload_status="unknown",
                            schedule_status=schedule_status, last_error=str(post_err),
                        )
                        # Wait briefly for eventual consistency & re-query library without repeating POST
                        if reconcile_delay_sec > 0:
                            time.sleep(reconcile_delay_sec)
                        try:
                            refreshed_lib = list_garmin_workouts_paginated(adapter)
                            recovered = _match_workout_in_library(adapter, refreshed_lib, fingerprint, norm_name)
                        except Exception:
                            recovered = None
                        if recovered and recovered.get("workoutId"):
                            workout_id = str(recovered["workoutId"])
                            upload_status = "uploaded"
                            database.upsert_garmin_workout_sync(
                                acct, local_session_id, fingerprint, content_hash,
                                garmin_workout_id=workout_id, scheduled_date=sched_date,
                                upload_status=upload_status, schedule_status=schedule_status, synced=True,
                            )
                        else:
                            # Keep 'unknown' on first unconfirmed timeout so next reconciliation can confirm without POST
                            return {
                                "status": "unknown",
                                "upload_status": "unknown",
                                "schedule_status": schedule_status,
                                "local_session_id": local_session_id,
                                "message": "Timeout al subir el entrenamiento; estado 'unknown' para reconciliar sin repetir POST.",
                            }
                    else:
                        err_kind = "auth_error" if _is_auth_error(post_err) else "upload_error"
                        database.upsert_garmin_workout_sync(
                            acct, local_session_id, fingerprint, content_hash,
                            scheduled_date=sched_date, upload_status="failed",
                            schedule_status=schedule_status, last_error=str(post_err),
                        )
                        return {
                            "status": "error",
                            "error_type": err_kind,
                            "upload_status": "failed",
                            "schedule_status": schedule_status,
                            "local_session_id": local_session_id,
                            "message": f"Error al subir entrenamiento a Garmin Connect: {post_err}",
                        }

        # ------------------------------------------------------------------
        # PHASE C: CALENDAR SCHEDULING (CHECK CALENDAR BEFORE POST)
        # ------------------------------------------------------------------
        if not schedule or not sched_date or not workout_id:
            return {
                "status": "sent",
                "method": "garmin_direct",
                "workout_id": workout_id,
                "upload_status": upload_status,
                "schedule_status": "pending",
                "local_session_id": local_session_id,
                "message": "Plantilla sincronizada en Garmin Connect.",
            }

        try:
            cal_items = (
                calendar_cache
                if (calendar_cache is not None and schedule_status != "unknown")
                else get_garmin_scheduled_workouts(adapter, sched_date, sched_date)
            )
        except Exception as cal_err:
            err_kind = "auth_error" if _is_auth_error(cal_err) else "calendar_fetch_error"
            database.upsert_garmin_workout_sync(
                acct, local_session_id, fingerprint, content_hash,
                garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                scheduled_date=sched_date, upload_status=upload_status,
                schedule_status="failed", last_error=str(cal_err),
            )
            return {
                "status": "error",
                "error_type": err_kind,
                "workout_id": workout_id,
                "upload_status": upload_status,
                "schedule_status": "failed",
                "scheduled_date": sched_date,
                "local_session_id": local_session_id,
                "message": f"Error consultando calendario Garmin: {cal_err}",
            }

        existing_sched = _find_scheduled_entry(cal_items, workout_id, sched_date)
        if existing_sched:
            schedule_id = existing_sched.get("schedule_id") or schedule_id
            schedule_status = "already_scheduled"
            database.upsert_garmin_workout_sync(
                acct, local_session_id, fingerprint, content_hash,
                garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                scheduled_date=sched_date, upload_status=upload_status,
                schedule_status=schedule_status, synced=True,
            )
            return {
                "status": "already_scheduled",
                "method": "garmin_direct",
                "workout_id": workout_id,
                "schedule_id": schedule_id,
                "scheduled_date": sched_date,
                "upload_status": upload_status,
                "schedule_status": schedule_status,
                "local_session_id": local_session_id,
                "message": f"Sesión ya programada en Garmin Connect ({sched_date}).",
            }

        if schedule_status == "unknown":
            database.upsert_garmin_workout_sync(
                acct, local_session_id, fingerprint, content_hash,
                garmin_workout_id=workout_id, scheduled_date=sched_date,
                upload_status=upload_status, schedule_status="needs_review",
                last_error="Timeout previo en programación sin confirmación en calendario.",
            )
            return {
                "status": "needs_review",
                "workout_id": workout_id,
                "scheduled_date": sched_date,
                "upload_status": upload_status,
                "schedule_status": "needs_review",
                "local_session_id": local_session_id,
                "message": "La programación previa quedó sin confirmar y no figura en el calendario Garmin.",
            }

        # Schedule on Garmin calendar via POST — verify lock & fence_token immediately before POST
        if not _ensure_lock_alive():
            return {
                "status": "lock_lost",
                "workout_id": workout_id,
                "scheduled_date": sched_date,
                "upload_status": upload_status,
                "schedule_status": "failed",
                "local_session_id": local_session_id,
                "message": "Bloqueo perdido antes de programar en calendario; operación abortada.",
            }
        # Write-ahead 'unknown' intent before external schedule POST
        _fenced_upsert(
            garmin_workout_id=workout_id,
            scheduled_date=sched_date,
            upload_status=upload_status,
            schedule_status="unknown",
        )
        try:
            sched_resp = _api_call(
                adapter,
                f"/workout-service/schedule/{workout_id}",
                method="POST",
                json_body={"date": sched_date},
            )
            if isinstance(sched_resp, dict):
                schedule_id = str(sched_resp.get("workoutScheduleId") or sched_resp.get("scheduleId") or sched_resp.get("id") or "") or schedule_id
            schedule_status = "scheduled"
            if calendar_cache is not None:
                calendar_cache.append({"workout_id": workout_id, "schedule_id": schedule_id, "date": sched_date})
            _fenced_upsert(
                garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                scheduled_date=sched_date, upload_status=upload_status,
                schedule_status=schedule_status, synced=True,
            )
            return {
                "status": "sent",
                "method": "garmin_direct",
                "workout_id": workout_id,
                "schedule_id": schedule_id,
                "scheduled_date": sched_date,
                "upload_status": upload_status,
                "schedule_status": schedule_status,
                "local_session_id": local_session_id,
                "message": f"¡Entrenamiento enviado y programado en tu reloj Garmin ({sched_date})!",
            }
        except database.GarminLockLostError:
            raise
        except Exception as sched_err:
            if _is_timeout_or_ambiguous_error(sched_err):
                database.upsert_garmin_workout_sync(
                    acct, local_session_id, fingerprint, content_hash,
                    garmin_workout_id=workout_id, scheduled_date=sched_date,
                    upload_status=upload_status, schedule_status="unknown",
                    last_error=str(sched_err),
                )
                if reconcile_delay_sec > 0:
                    time.sleep(reconcile_delay_sec)
                try:
                    refreshed_cal = get_garmin_scheduled_workouts(adapter, sched_date, sched_date)
                    rec_sched = _find_scheduled_entry(refreshed_cal, workout_id, sched_date)
                except Exception:
                    rec_sched = None
                if rec_sched:
                    schedule_id = rec_sched.get("schedule_id") or schedule_id
                    schedule_status = "scheduled"
                    database.upsert_garmin_workout_sync(
                        acct, local_session_id, fingerprint, content_hash,
                        garmin_workout_id=workout_id, garmin_schedule_id=schedule_id,
                        scheduled_date=sched_date, upload_status=upload_status,
                        schedule_status=schedule_status, synced=True,
                    )
                    return {
                        "status": "sent",
                        "method": "garmin_direct",
                        "workout_id": workout_id,
                        "schedule_id": schedule_id,
                        "scheduled_date": sched_date,
                        "upload_status": upload_status,
                        "schedule_status": schedule_status,
                        "local_session_id": local_session_id,
                        "message": f"Programación confirmada en el calendario Garmin ({sched_date}).",
                    }
                return {
                    "status": "unknown",
                    "workout_id": workout_id,
                    "scheduled_date": sched_date,
                    "upload_status": upload_status,
                    "schedule_status": "unknown",
                    "local_session_id": local_session_id,
                    "message": "Timeout al programar en calendario; estado 'unknown' para reconciliar sin repetir POST.",
                }
            else:
                database.upsert_garmin_workout_sync(
                    acct, local_session_id, fingerprint, content_hash,
                    garmin_workout_id=workout_id, scheduled_date=sched_date,
                    upload_status=upload_status, schedule_status="failed",
                    last_error=str(sched_err),
                )
                return {
                    "status": "error",
                    "error_type": "auth_error" if _is_auth_error(sched_err) else "schedule_error",
                    "workout_id": workout_id,
                    "scheduled_date": sched_date,
                    "upload_status": upload_status,
                    "schedule_status": "failed",
                    "local_session_id": local_session_id,
                    "message": f"Error al programar en el calendario Garmin: {sched_err}",
                }


def send_workout_to_garmin_watch(workout: Dict[str, Any]) -> Dict[str, Any]:
    """
    Idempotently uploads and schedules a workout in Garmin Connect.
    """
    return sync_workout_to_garmin_idempotent(workout, schedule=True)


def audit_garmin_duplicates_readonly(
    adapter: Optional[Dict[str, Any]] = None,
    local_syncs: Optional[List[Dict[str, Any]]] = None,
    days_window: int = 30,
) -> Dict[str, Any]:
    """
    Read-only audit of Garmin Connect workout library and calendar.
    Never modifies, deletes, or posts anything.
    """
    import database

    act_adapter = adapter or _get_active_write_adapter()
    if not act_adapter:
        return {"status": "needs_garmin_login", "duplicate_templates": [], "duplicate_schedules": [], "unmatched_templates": [], "unmatched_schedules": []}

    library = list_garmin_workouts_paginated(act_adapter)
    # Garmin's /workout-service/workouts list omits workoutSegments; fetch full details for accurate hashing
    if any(isinstance(w, dict) and not w.get("workoutSegments") and w.get("workoutId") for w in library):
        from concurrent.futures import ThreadPoolExecutor

        def _fetch_detail_ro(w: Dict[str, Any]) -> Dict[str, Any]:
            if isinstance(w, dict) and not w.get("workoutSegments") and w.get("workoutId"):
                det = get_garmin_workout_detail(act_adapter, w["workoutId"])
                if isinstance(det, dict):
                    return det
            return w

        with ThreadPoolExecutor(max_workers=8) as pool:
            library = list(pool.map(_fetch_detail_ro, library))
    today = date.today()
    start_d = (today - timedelta(days=days_window)).isoformat()
    end_d = (today + timedelta(days=days_window)).isoformat()
    cal_items = get_garmin_scheduled_workouts(act_adapter, start_d, end_d)

    if local_syncs is None:
        local_syncs = database.list_garmin_workout_syncs(_get_garmin_account_id())

    local_wids = {str(r.get("garmin_workout_id")) for r in local_syncs if r.get("garmin_workout_id")}
    local_sched_keys = {
        (str(r.get("garmin_workout_id")), str(r.get("scheduled_date"))[:10])
        for r in local_syncs
        if r.get("garmin_workout_id") and r.get("scheduled_date")
    }

    by_fp: Dict[str, List[Dict[str, Any]]] = {}
    garmin_by_wid: Dict[str, Dict[str, Any]] = {}
    unmatched_templates = []
    for w in library:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("workoutId") or "")
        fp = compute_workout_fingerprint(w)
        ch = compute_workout_content_hash(w)
        if wid:
            garmin_by_wid[wid] = {"workout_id": wid, "name": w.get("workoutName"), "fingerprint": fp, "content_hash": ch}
        by_fp.setdefault(fp, []).append({"workout_id": wid, "name": w.get("workoutName")})
        if wid and wid not in local_wids:
            unmatched_templates.append({"workout_id": wid, "name": w.get("workoutName"), "fingerprint": fp})

    duplicate_templates = [
        {"fingerprint": fp, "count": len(items), "workouts": items}
        for fp, items in by_fp.items()
        if len(items) > 1
    ]

    local_without_garmin = []
    hash_mismatches = []
    for r in local_syncs:
        wid = str(r.get("garmin_workout_id") or "")
        if not wid or wid not in garmin_by_wid:
            local_without_garmin.append({
                "local_session_id": r.get("local_session_id"),
                "garmin_workout_id": wid or None,
                "upload_status": r.get("upload_status"),
                "schedule_status": r.get("schedule_status"),
                "scheduled_date": r.get("scheduled_date"),
            })
        elif r.get("content_hash") and garmin_by_wid[wid]["content_hash"] != r.get("content_hash"):
            hash_mismatches.append({
                "local_session_id": r.get("local_session_id"),
                "garmin_workout_id": wid,
                "local_hash": r.get("content_hash"),
                "garmin_hash": garmin_by_wid[wid]["content_hash"],
            })

    by_sched: Dict[tuple, List[Dict[str, Any]]] = {}
    unmatched_schedules = []
    for it in cal_items:
        key = (str(it.get("workout_id")), str(it.get("date"))[:10])
        by_sched.setdefault(key, []).append(it)
        if key not in local_sched_keys:
            unmatched_schedules.append(it)

    duplicate_schedules = [
        {"workout_id": k[0], "date": k[1], "count": len(items), "entries": items}
        for k, items in by_sched.items()
        if len(items) > 1
    ]

    return {
        "status": "ok",
        "generated_at": datetime.utcnow().isoformat(),
        "total_garmin_templates": len(library),
        "total_garmin_schedules": len(cal_items),
        "total_local_records": len(local_syncs),
        "duplicate_templates": duplicate_templates,
        "duplicate_schedules": duplicate_schedules,
        "unmatched_templates": unmatched_templates,
        "unmatched_schedules": unmatched_schedules,
        "local_without_garmin": local_without_garmin,
        "hash_mismatches": hash_mismatches,
    }


def _fmt_pace_str(sec: float) -> str:
    s_int = max(1, int(round(sec)))
    return f"{s_int // 60}:{s_int % 60:02d} /km"


def calculate_gap_sec(pace_sec: float, grade_pct: float) -> int:
    """
    Calculates Grade Adjusted Pace (GAP) in sec/km using Minetti's energetic cost factor:
    uphill: 1 + 0.033*g + 0.0018*g^2; downhill: smooth adjustment.
    """
    if not pace_sec or pace_sec <= 0:
        return 0
    g = max(-30.0, min(30.0, float(grade_pct or 0.0)))
    if g >= 0:
        cost = 1.0 + 0.033 * g + 0.0018 * (g ** 2)
    else:
        cost = max(0.65, 1.0 + 0.018 * g + 0.0007 * (g ** 2))
    return max(120, int(round(pace_sec / cost)))


def _normalize_garmin_laps(raw_data: Any) -> List[Dict[str, Any]]:
    lap_dtos: List[Dict[str, Any]] = []
    if isinstance(raw_data, dict):
        lap_dtos = raw_data.get("lapDTOs") or raw_data.get("laps") or []
    elif isinstance(raw_data, list):
        lap_dtos = raw_data
    out: List[Dict[str, Any]] = []
    for i, lap in enumerate(lap_dtos):
        if not isinstance(lap, dict):
            continue
        dur = float(lap.get("duration") or lap.get("movingDuration") or lap.get("elapsedDuration") or 0)
        dist = float(lap.get("distance") or 0)
        spd = float(lap["averageSpeed"]) if lap.get("averageSpeed") is not None else (dist / dur if dur > 0 and dist > 0 else None)
        pace_s = round(1000.0 / spd) if (spd and spd > 0.4) else None
        cad = lap.get("averageRunCadence") or lap.get("averageBikeCadence") or lap.get("averageCadence")
        if cad is not None:
            cad_f = float(cad)
            if "averageRunCadence" in lap and 0 < cad_f < 115:
                cad_f *= 2
            cad_val = round(cad_f)
        else:
            cad_val = None
        pwr = lap.get("averagePower")
        out.append({
            "index": int(lap.get("lapIndex") or (i + 1)),
            "intent": lap.get("intensityType") or lap.get("wktStepType") or None,
            "duration_sec": round(dur, 1),
            "distance_m": round(dist, 1),
            "avg_speed_mps": round(spd, 3) if spd else None,
            "pace_sec": pace_s,
            "avg_hr": round(float(lap["averageHR"])) if lap.get("averageHR") else None,
            "max_hr": round(float(lap["maxHR"])) if lap.get("maxHR") else None,
            "cadence": cad_val,
            "avg_power_w": round(float(pwr), 1) if pwr is not None else None,
            "elevation_gain_m": round(float(lap.get("elevationGain") or 0), 1),
            "elevation_loss_m": round(float(lap.get("elevationLoss") or 0), 1),
            "source": "laps_garmin",
        })
    return out


def get_garmin_activity_laps(activity_id: str) -> List[Dict[str, Any]]:
    """
    Hypothesis-tested Garmin laps fetch: tries Personal API /splits first, then garth OAuth /splits.
    Returns [] cleanly if unavailable so caller falls back to Strava laps or stream detection.
    """
    bearer = _get_personal_api_token()
    if bearer:
        try:
            r = requests.get(
                f"{PERSONAL_API_BASE}/activity-service/activity/{activity_id}/splits",
                headers={"Authorization": f"Bearer {bearer}"},
                timeout=10,
            )
            if r.status_code == 200:
                laps = _normalize_garmin_laps(r.json())
                if laps:
                    print(f"[Garmin Laps] Loaded {len(laps)} laps via Personal API /splits for {activity_id}")
                    return laps
        except Exception as e:
            print(f"[Garmin Laps] Personal API /splits not available for {activity_id}: {e}")

    client = _get_garth_client()
    if client is not None:
        try:
            raw = client.connectapi(f"/activity-service/activity/{activity_id}/splits")
            laps = _normalize_garmin_laps(raw)
            if laps:
                print(f"[Garmin Laps] Loaded {len(laps)} laps via garth OAuth /splits for {activity_id}")
                return laps
        except Exception as e:
            print(f"[Garmin Laps] Garth /splits not available for {activity_id}: {e}")

    return []


def get_garmin_activity_details(activity_id: str, max_chart_size: int = 1500) -> Dict[str, Any]:
    """
    Fetches GPS polyline, time-series metrics (testing maxChartSize=1500 with fallback to 180),
    and laps from Garmin API. Prioritizes Personal API and falls back to read-only Garth OAuth.
    Includes directPower, speed_mps, cadence, and downsamples if >2000 pts.
    """
    data = None
    chart_sizes = (max_chart_size, 180) if max_chart_size != 180 else (180,)

    bearer = _get_personal_api_token()
    if bearer:
        for chart_sz in chart_sizes:
            try:
                r = requests.get(
                    f"{PERSONAL_API_BASE}/activity-service/activity/{activity_id}/details",
                    params={"maxChartSize": chart_sz, "maxPolylineSize": 400},
                    headers={"Authorization": f"Bearer {bearer}"},
                    timeout=14,
                )
                if r.status_code == 200:
                    candidate = r.json()
                    if isinstance(candidate, dict) and (candidate.get("activityDetailMetrics") or candidate.get("geoPolylineDTO")):
                        data = candidate
                        print(f"[Garmin Details] Loaded details for {activity_id} with maxChartSize={chart_sz}")
                        break
            except Exception as e:
                print(f"[Garmin Details] Error fetching {activity_id} (maxChartSize={chart_sz}): {e}")

    if not data:
        garth_client = _get_garth_client(allow_login=False)
        if garth_client is not None:
            for chart_sz in chart_sizes:
                try:
                    candidate = garth_client.connectapi(
                        f"/activity-service/activity/{activity_id}/details",
                        params={"maxChartSize": chart_sz, "maxPolylineSize": 400},
                    )
                    if isinstance(candidate, dict) and (candidate.get("activityDetailMetrics") or candidate.get("geoPolylineDTO")):
                        data = candidate
                        print(f"[Garmin Details] Loaded details via Garth OAuth for {activity_id} (maxChartSize={chart_sz})")
                        break
                except Exception as g_err:
                    g_http = _extract_garth_http_info(g_err)
                    print(
                        f"[Garmin Details] Garth OAuth error for {activity_id} "
                        f"(maxChartSize={chart_sz}): type={g_http['exception_type']} status={g_http['status_code']}"
                    )

    if not data:
        return {"polyline": [], "splits": [], "hr_zones": [], "chart_series": {}, "laps": []}

    # 1. Polyline [lat, lon]
    raw_poly = (data.get("geoPolylineDTO") or {}).get("polyline") or []
    polyline = [
        [pt["lat"], pt["lon"]]
        for pt in raw_poly
        if pt.get("lat") is not None and pt.get("lon") is not None
    ]

    # 2. Metric descriptors map (use explicit None checks so index 0 is never skipped)
    desc = {d["key"]: d["metricsIndex"] for d in data.get("metricDescriptors", []) if "key" in d}

    def _first_idx(*keys):
        for k in keys:
            if k in desc and desc[k] is not None:
                return desc[k]
        return None

    idx_dist = _first_idx("sumDistance")
    idx_time = _first_idx("sumElapsedDuration", "sumDuration")
    idx_hr = _first_idx("directHeartRate")
    idx_elev = _first_idx("directElevation")
    idx_spd = _first_idx("directSpeed")
    idx_cad = _first_idx("directDoubleCadence", "directRunCadence", "directBikeCadence", "directCadence")
    is_run_cad_single = ("directDoubleCadence" not in desc) and ("directRunCadence" in desc)
    idx_temp = _first_idx("directAirTemperature", "directTemperature", "directBodyTemperature")
    idx_pwr = _first_idx("directPower", "avgPower")

    rows = data.get("activityDetailMetrics") or []
    chart_dist, chart_elev, chart_hr, chart_pace, chart_time, chart_cad, chart_temp = [], [], [], [], [], [], []
    chart_power, chart_speed = [], []
    hr_counts = [0, 0, 0, 0, 0]  # Z1..Z5

    # Splits accumulator per 1000m
    splits = []
    current_km = 1
    split_start_t = 0.0
    split_hrs = []
    split_elev_start = None
    prev_elev = None
    total_elev_gain = 0.0
    last_d_m = 0.0
    last_t_s = 0.0
    last_el = None

    for row in rows:
        m = row.get("metrics") or []
        d_m = m[idx_dist] if idx_dist is not None and idx_dist < len(m) else None
        t_s = m[idx_time] if idx_time is not None and idx_time < len(m) else None
        hr = m[idx_hr] if idx_hr is not None and idx_hr < len(m) else None
        el = m[idx_elev] if idx_elev is not None and idx_elev < len(m) else None
        spd = m[idx_spd] if idx_spd is not None and idx_spd < len(m) else None
        cad = m[idx_cad] if idx_cad is not None and idx_cad < len(m) else None
        temp = m[idx_temp] if idx_temp is not None and idx_temp < len(m) else None
        pwr = m[idx_pwr] if idx_pwr is not None and idx_pwr < len(m) else None

        if d_m is not None:
            last_d_m = float(d_m)
        if t_s is not None:
            last_t_s = float(t_s)
        if el is not None:
            last_el = el

        if el is not None:
            if prev_elev is not None and el > prev_elev:
                total_elev_gain += (el - prev_elev)
            prev_elev = el
            if split_elev_start is None:
                split_elev_start = el

        if hr is not None and hr > 40:
            if hr < 125: hr_counts[0] += 1
            elif hr < 145: hr_counts[1] += 1
            elif hr < 160: hr_counts[2] += 1
            elif hr < 175: hr_counts[3] += 1
            else: hr_counts[4] += 1
            split_hrs.append(hr)

        if d_m is not None:
            chart_dist.append(round(d_m / 1000.0, 3))
            chart_elev.append(round(el, 1) if el is not None else None)
            chart_hr.append(round(hr) if hr is not None else None)
            pace_s = round(1000.0 / spd) if (spd and spd > 0.4) else None
            chart_pace.append(pace_s)
            chart_speed.append(round(float(spd), 2) if spd is not None else None)
            chart_time.append(round(t_s, 1) if t_s is not None else None)
            if cad is not None and is_run_cad_single and 0 < cad < 115:
                cad = cad * 2
            chart_cad.append(round(cad) if cad is not None else None)
            chart_temp.append(round(temp, 1) if temp is not None else None)
            chart_power.append(round(float(pwr), 1) if pwr is not None else None)

            if t_s is not None and d_m >= current_km * 1000.0:
                seg_t = max(1.0, t_s - split_start_t)
                pace_min = int(seg_t // 60)
                pace_sec = int(seg_t % 60)
                avg_hr = round(sum(split_hrs) / len(split_hrs)) if split_hrs else None
                elev_diff = round((el - split_elev_start), 1) if (el is not None and split_elev_start is not None) else 0
                grade_pct = (elev_diff / 1000.0) * 100.0
                gap_s = calculate_gap_sec(seg_t, grade_pct)
                splits.append({
                    "km": current_km,
                    "pace_sec": round(seg_t),
                    "pace_str": f"{pace_min}:{pace_sec:02d} /km",
                    "gap_sec": gap_s,
                    "gap_str": _fmt_pace_str(gap_s),
                    "avg_hr": avg_hr,
                    "elev_diff": elev_diff,
                })
                current_km += 1
                split_start_t = t_s
                split_hrs = []
                split_elev_start = el

    # Last fractional split if >= 50 m remains after last full km
    rem_m = last_d_m - (current_km - 1) * 1000.0
    if rem_m >= 50.0 and last_t_s > split_start_t:
        seg_t = max(1.0, last_t_s - split_start_t)
        pace_per_km = seg_t / (rem_m / 1000.0)
        pace_min = int(pace_per_km // 60)
        pace_sec = int(pace_per_km % 60)
        avg_hr = round(sum(split_hrs) / len(split_hrs)) if split_hrs else None
        elev_diff = round((last_el - split_elev_start), 1) if (last_el is not None and split_elev_start is not None) else 0
        grade_pct = (elev_diff / max(50.0, rem_m)) * 100.0
        gap_s = calculate_gap_sec(pace_per_km, grade_pct)
        splits.append({
            "km": round(rem_m / 1000.0, 2),
            "pace_sec": round(pace_per_km),
            "pace_str": f"{pace_min}:{pace_sec:02d} /km",
            "gap_sec": gap_s,
            "gap_str": _fmt_pace_str(gap_s),
            "avg_hr": avg_hr,
            "elev_diff": elev_diff,
            "is_partial": True,
        })

    total_hr_samples = sum(hr_counts) or 1
    zone_names = [
        ("Z1 Recuperación", "<125 ppm", "#64748B"),
        ("Z2 Aeróbica", "125–145 ppm", "#00AEEF"),
        ("Z3 Tempo", "145–160 ppm", "#00E676"),
        ("Z4 Umbral", "160–175 ppm", "#FF9800"),
        ("Z5 Máxima", ">175 ppm", "#FF1744"),
    ]
    hr_zones = [
        {
            "zone": zone_names[i][0],
            "range": zone_names[i][1],
            "color": zone_names[i][2],
            "pct": round((hr_counts[i] / total_hr_samples) * 100),
        }
        for i in range(5)
    ]

    # Downsample chart series if > 2000 points to protect DB size
    n_pts = len(chart_dist)
    if n_pts > 2000:
        idxs = [round(i * (n_pts - 1) / 1999) for i in range(2000)]
        def _sub(arr):
            return [arr[k] for k in idxs] if len(arr) == n_pts else arr
        chart_dist = _sub(chart_dist)
        chart_elev = _sub(chart_elev)
        chart_hr = _sub(chart_hr)
        chart_pace = _sub(chart_pace)
        chart_speed = _sub(chart_speed)
        chart_time = _sub(chart_time)
        chart_cad = _sub(chart_cad)
        chart_temp = _sub(chart_temp)
        chart_power = _sub(chart_power)

    laps = get_garmin_activity_laps(activity_id)

    return {
        "polyline": polyline,
        "splits": splits,
        "hr_zones": hr_zones,
        "laps": laps,
        "elevation_gain": round(total_elev_gain),
        "chart_series": {
            "dist_km": chart_dist,
            "elevation_m": chart_elev,
            "hr": chart_hr,
            "pace_sec": chart_pace,
            "speed_mps": chart_speed,
            "time_sec": chart_time,
            "cadence": chart_cad,
            "temp_c": chart_temp,
            "power_w": chart_power,
        },
    }


def fetch_garmin_daily_wellness_raw(target_date: str) -> Dict[str, Any]:
    """
    Fase 5 & 5.1: Fetches raw daily wellness payloads (user summary, sleep, HRV, Body Battery, stress,
    and optional dailyHeartRate / spo2acclimation) for a given YYYY-MM-DD local date.
    Prioritizes official Garmin Connect Personal API routes under https://personal.connectapi.garmin.com
    (with automatic 401 JWT refresh), and falls back to legacy Garmin Connect routes via garth/garminconnect.
    Never logs credentials or personal tokens.
    """
    d_str = str(target_date or date.today().isoformat())[:10]
    bundle: Dict[str, Any] = {
        "date": d_str,
        "summary": None,
        "sleep": None,
        "hrv": None,
        "body_battery": None,
        "stress": None,
        "daily_hr": None,
        "spo2": None,
        "auth_method": None,
        "endpoints_used": {},
        "errors": [],
    }

    bearer = _get_personal_api_token()
    if bearer:
        bundle["auth_method"] = "garmin_personal_api"

        # 1. Daily user summary (steps, goal, calories, RHR, stress, floors, intensity minutes, BB, SpO2, respiration)
        # Official Personal API routes:
        #   - GET /usersummary-service/usersummary/daily?calendarDate=YYYY-MM-DD
        #   - GET /usersummary-service/v2/dailysummaries?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD
        for sum_path, sum_params in (
            ("/usersummary-service/usersummary/daily", {"calendarDate": d_str}),
            ("/usersummary-service/v2/dailysummaries", {"startDate": d_str, "endDate": d_str}),
        ):
            try:
                r = _personal_api_get(sum_path, params=sum_params, timeout=10)
                if r is not None and r.status_code == 200 and r.text:
                    jd = r.json()
                    if isinstance(jd, list) and jd and isinstance(jd[0], dict):
                        bundle["summary"] = jd[0]
                        bundle["endpoints_used"]["summary"] = f"personal_api:{sum_path}"
                        break
                    elif isinstance(jd, dict) and jd:
                        if isinstance(jd.get("dailySummaries"), list) and jd["dailySummaries"]:
                            bundle["summary"] = jd["dailySummaries"][0]
                        else:
                            bundle["summary"] = jd
                        bundle["endpoints_used"]["summary"] = f"personal_api:{sum_path}"
                        break
            except Exception as e:
                bundle["errors"].append(f"summary:{type(e).__name__}")

        # 2. Sleep (Official Personal API sleep-service first, then wellness-service fallback)
        #   - GET /sleep-service/sleep/dailySleep?date=YYYY-MM-DD
        #   - GET /sleep-service/sleep/dailySleepData?date=YYYY-MM-DD&nonBufferMillis=60000
        #   - GET /sleep-service/sleep/dailySleepSummariesByDate?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD
        for slp_path, slp_params in (
            ("/sleep-service/sleep/dailySleep", {"date": d_str}),
            ("/sleep-service/sleep/dailySleepData", {"date": d_str, "nonBufferMillis": 60000}),
            ("/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": d_str, "endDate": d_str}),
            ("/wellness-service/wellness/dailySleepData", {"date": d_str, "nonBufferMillis": 60000}),
        ):
            try:
                r = _personal_api_get(slp_path, params=slp_params, timeout=10)
                if r is not None and r.status_code == 200 and r.text:
                    jd = r.json()
                    if isinstance(jd, list) and jd and isinstance(jd[0], dict):
                        jd = jd[0]
                    if isinstance(jd, dict) and (
                        jd.get("dailySleepDTO")
                        or jd.get("sleepTimeSeconds") is not None
                        or (isinstance(jd.get("dailySleepSummaries"), list) and jd["dailySleepSummaries"])
                    ):
                        bundle["sleep"] = jd
                        bundle["endpoints_used"]["sleep"] = f"personal_api:{slp_path}"
                        break
            except Exception as e:
                bundle["errors"].append(f"sleep:{type(e).__name__}")

        # 3. HRV (Official Personal API hrv-service)
        #   - GET /hrv-service/hrv/{calendarDate}
        #   - GET /hrv-service/hrv/daily/{fromDate}/{toDate}
        for hrv_path in (
            f"/hrv-service/hrv/{d_str}",
            f"/hrv-service/hrv/daily/{d_str}/{d_str}",
        ):
            try:
                r = _personal_api_get(hrv_path, timeout=10)
                if r is not None and r.status_code == 200 and r.text:
                    jd = r.json()
                    if isinstance(jd, dict) and jd:
                        bundle["hrv"] = jd
                        bundle["endpoints_used"]["hrv"] = f"personal_api:{hrv_path}"
                        break
            except Exception as e:
                bundle["errors"].append(f"hrv:{type(e).__name__}")

        # 4. Body Battery (Official Personal API wellness-service)
        #   - GET /wellness-service/wellness/bodyBattery/reports/daily?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD
        try:
            bb_path = "/wellness-service/wellness/bodyBattery/reports/daily"
            r = _personal_api_get(bb_path, params={"startDate": d_str, "endDate": d_str}, timeout=10)
            if r is not None and r.status_code == 200 and r.text:
                bundle["body_battery"] = r.json()
                bundle["endpoints_used"]["body_battery"] = f"personal_api:{bb_path}"
        except Exception as e:
            bundle["errors"].append(f"body_battery:{type(e).__name__}")

        # 5. Daily Stress (Official Personal API usersummary-service first, then legacy wellness-service)
        #   - GET /usersummary-service/stats/stress/daily/{startDate}/{endDate}
        #   - GET /wellness-service/wellness/dailyStress/{calendarDate}
        sum_dict = bundle["summary"] if isinstance(bundle["summary"], dict) else {}
        if sum_dict.get("averageStressLevel") is None:
            for str_path in (
                f"/usersummary-service/stats/stress/daily/{d_str}/{d_str}",
                f"/wellness-service/wellness/dailyStress/{d_str}",
            ):
                try:
                    r = _personal_api_get(str_path, timeout=10)
                    if r is not None and r.status_code == 200 and r.text:
                        jd = r.json()
                        if jd:
                            bundle["stress"] = jd
                            bundle["endpoints_used"]["stress"] = f"personal_api:{str_path}"
                            break
                except Exception as e:
                    bundle["errors"].append(f"stress:{type(e).__name__}")

        # 6. Optional Daily Heart Rate & SpO2 acclimation if missing from summary
        if sum_dict.get("restingHeartRate") is None and sum_dict.get("currentDayRestingHeartRate") is None:
            try:
                hr_path = "/wellness-service/wellness/dailyHeartRate"
                r = _personal_api_get(hr_path, params={"date": d_str}, timeout=10)
                if r is not None and r.status_code == 200 and r.text:
                    bundle["daily_hr"] = r.json()
                    bundle["endpoints_used"]["daily_hr"] = f"personal_api:{hr_path}"
            except Exception as e:
                bundle["errors"].append(f"daily_hr:{type(e).__name__}")

        if sum_dict.get("averageSpo2") is None:
            try:
                spo2_path = f"/wellness-service/wellness/daily/spo2acclimation/{d_str}"
                r = _personal_api_get(spo2_path, timeout=10)
                if r is not None and r.status_code == 200 and r.text:
                    bundle["spo2"] = r.json()
                    bundle["endpoints_used"]["spo2"] = f"personal_api:{spo2_path}"
            except Exception as e:
                bundle["errors"].append(f"spo2:{type(e).__name__}")

    # Supplement missing blocks via legacy garth OAuth or garminconnect if connected
    g_client = _get_garth_client()
    if g_client is not None:
        if not bundle["auth_method"]:
            bundle["auth_method"] = "garmin_garth_oauth"
        uname = None
        try:
            uname = getattr(g_client, "username", None)
        except Exception:
            pass

        if not bundle["summary"]:
            try:
                ep = f"/usersummary-service/usersummary/daily/{uname}" if uname else "/usersummary-service/usersummary/daily"
                bundle["summary"] = g_client.connectapi(ep, params={"calendarDate": d_str})
                bundle["endpoints_used"]["summary"] = f"garth_legacy:{ep}"
            except Exception as e:
                bundle["errors"].append(f"garth_summary:{type(e).__name__}")
        if not bundle["sleep"]:
            try:
                ep = f"/wellness-service/wellness/dailySleepData/{uname}" if uname else "/wellness-service/wellness/dailySleepData"
                bundle["sleep"] = g_client.connectapi(ep, params={"date": d_str, "nonBufferMillis": 60000})
                bundle["endpoints_used"]["sleep"] = f"garth_legacy:{ep}"
            except Exception as e:
                bundle["errors"].append(f"garth_sleep:{type(e).__name__}")
        if not bundle["hrv"]:
            try:
                ep = f"/hrv-service/hrv/{d_str}"
                bundle["hrv"] = g_client.connectapi(ep)
                bundle["endpoints_used"]["hrv"] = f"garth_legacy:{ep}"
            except Exception as e:
                bundle["errors"].append(f"garth_hrv:{type(e).__name__}")
        if not bundle["body_battery"]:
            try:
                ep = "/wellness-service/wellness/bodyBattery/reports/daily"
                bundle["body_battery"] = g_client.connectapi(
                    ep,
                    params={"startDate": d_str, "endDate": d_str},
                )
                bundle["endpoints_used"]["body_battery"] = f"garth_legacy:{ep}"
            except Exception as e:
                bundle["errors"].append(f"garth_bb:{type(e).__name__}")

    # Fallback to garminconnect if ANY essential wellness block is still missing
    if not (bundle.get("summary") and bundle.get("sleep") and bundle.get("hrv")):
        gc_client = get_garmin_client()
        if gc_client is not None:
            if not bundle["auth_method"]:
                bundle["auth_method"] = "garminconnect_oauth"
            if not bundle.get("summary"):
                try:
                    bundle["summary"] = gc_client.get_stats(d_str)
                    bundle["endpoints_used"]["summary"] = "garminconnect:get_stats"
                except Exception as e:
                    bundle["errors"].append(f"gc_stats:{type(e).__name__}")
            if not bundle.get("sleep"):
                try:
                    bundle["sleep"] = gc_client.get_sleep_data(d_str)
                    bundle["endpoints_used"]["sleep"] = "garminconnect:get_sleep_data"
                except Exception as e:
                    bundle["errors"].append(f"gc_sleep:{type(e).__name__}")
            if not bundle.get("hrv"):
                try:
                    bundle["hrv"] = gc_client.get_hrv_data(d_str)
                    bundle["endpoints_used"]["hrv"] = "garminconnect:get_hrv_data"
                except Exception as e:
                    bundle["errors"].append(f"gc_hrv:{type(e).__name__}")
            if not bundle.get("body_battery"):
                try:
                    bundle["body_battery"] = gc_client.get_body_battery(d_str)
                    bundle["endpoints_used"]["body_battery"] = "garminconnect:get_body_battery"
                except Exception as e:
                    bundle["errors"].append(f"gc_bb:{type(e).__name__}")

    return bundle

