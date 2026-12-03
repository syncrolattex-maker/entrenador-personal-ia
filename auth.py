"""
auth.py — AaronFit 2.0 Subphase 6.6.2A: Real Authentication, Signed HttpOnly Sessions & CSRF Protection.
Single-owner athlete authentication using environment-configured credentials and secrets.
Never stores passwords or secrets in code.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request, Response

import database

SESSION_COOKIE_NAME = "aaronfit_session"
CSRF_COOKIE_NAME = "aaronfit_csrf"
DEFAULT_SESSION_TTL_SEC = 60 * 60 * 12  # 12 hours
_PBKDF2_ITERATIONS = 310_000
_REVOKED_JTIS_MEM: Dict[str, float] = {}


def get_allowed_origins() -> List[str]:
    """
    Returns an explicit allow-list of origins for CORSMiddleware and Origin validation.
    Never returns '*' when allow_credentials=True.
    """
    raw = os.getenv("AARONFIT_ALLOWED_ORIGINS", "").strip()
    origins: List[str] = []
    if raw:
        for item in raw.split(","):
            val = item.strip().rstrip("/")
            if val and val != "*":
                origins.append(val)
    else:
        origins.extend([
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ])
    for env_key in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
        host = os.getenv(env_key, "").strip().rstrip("/")
        if host:
            url = host if host.startswith(("http://", "https://")) else f"https://{host}"
            if url not in origins:
                origins.append(url)
    return origins


def _get_session_secret() -> bytes:
    secret = os.getenv("AARONFIT_SESSION_SECRET", "").strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Autenticación no configurada en el servidor (falta AARONFIT_SESSION_SECRET).",
        )
    return secret.encode("utf-8")


def hash_password(password: str, *, salt_hex: Optional[str] = None, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """Generates a PBKDF2-HMAC-SHA256 password hash string for AARONFIT_AUTH_PASSWORD_HASH."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time PBKDF2-HMAC-SHA256 password verification."""
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected_hex = parts[3]
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def verify_owner_credentials(username: str, password: str) -> Optional[str]:
    """
    Verifies single-owner credentials against environment variables.
    Returns authenticated athlete_id ('aaron') on success, or None on failure.
    Fails closed (raises 503) if no password/hash env var is configured.
    """
    expected_user = (os.getenv("AARONFIT_AUTH_USERNAME", "aaron").strip() or "aaron").lower()
    pw_hash = os.getenv("AARONFIT_AUTH_PASSWORD_HASH", "").strip()
    plain_pw = os.getenv("AARONFIT_AUTH_PASSWORD", "").strip()
    if not pw_hash and not plain_pw:
        raise HTTPException(
            status_code=503,
            detail="Autenticación no configurada en el servidor.",
        )

    u_norm = (username or "").strip().lower()
    user_ok = hmac.compare_digest(u_norm.encode("utf-8"), expected_user.encode("utf-8"))
    if pw_hash:
        pw_ok = verify_password(password or "", pw_hash)
    else:
        pw_ok = hmac.compare_digest((password or "").encode("utf-8"), plain_pw.encode("utf-8"))

    if user_ok and pw_ok:
        return "aaron"
    return None


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(txt: str) -> bytes:
    pad = "=" * ((4 - (len(txt) % 4)) % 4)
    return base64.urlsafe_b64decode((txt + pad).encode("ascii"))


def create_session_token(athlete_id: str = "aaron", ttl_sec: int = DEFAULT_SESSION_TTL_SEC) -> Dict[str, Any]:
    """Creates a signed session token and associated CSRF token."""
    secret = _get_session_secret()
    now = int(time.time())
    payload = {
        "sub": athlete_id,
        "jti": secrets.token_hex(16),
        "iat": now,
        "exp": now + int(ttl_sec),
        "csrf": secrets.token_hex(16),
    }
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return {
        "token": f"{payload_b64}.{sig}",
        "csrf_token": payload["csrf"],
        "payload": payload,
    }


def _is_jti_revoked(jti: str) -> bool:
    now = time.time()
    exp = _REVOKED_JTIS_MEM.get(jti)
    if exp is not None:
        if now < exp:
            return True
        _REVOKED_JTIS_MEM.pop(jti, None)
    try:
        raw = database.get_setting("auth_revoked_jtis")
        if raw:
            mapping = json.loads(raw)
            if isinstance(mapping, dict) and jti in mapping and now < float(mapping[jti] or 0):
                _REVOKED_JTIS_MEM[jti] = float(mapping[jti])
                return True
    except Exception:
        pass
    return False


def revoke_session_jti(jti: str, exp_ts: int) -> None:
    """Revokes a session JTI in memory and DB so logged-out cookies cannot be replayed."""
    if not jti:
        return
    _REVOKED_JTIS_MEM[jti] = float(exp_ts)
    now = time.time()
    try:
        raw = database.get_setting("auth_revoked_jtis")
        mapping = json.loads(raw) if raw else {}
        if not isinstance(mapping, dict):
            mapping = {}
        cleaned = {k: v for k, v in mapping.items() if float(v or 0) > now}
        cleaned[jti] = float(exp_ts)
        # Keep bounded
        if len(cleaned) > 100:
            sorted_items = sorted(cleaned.items(), key=lambda x: float(x[1]), reverse=True)[:100]
            cleaned = dict(sorted_items)
        database.set_setting("auth_revoked_jtis", json.dumps(cleaned))
    except Exception:
        pass


def verify_session_token(token: str) -> Dict[str, Any]:
    """Verifies HMAC signature, expiration, subject, and server-side revocation."""
    if not token or "." not in token:
        raise HTTPException(status_code=401, detail="Sesión no válida o ausente.")
    secret = _get_session_secret()
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            raise HTTPException(status_code=401, detail="Firma de sesión inválida.")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("sub") != "aaron":
            raise HTTPException(status_code=401, detail="Sujeto de sesión no válido.")
        if int(payload.get("exp") or 0) <= int(time.time()):
            raise HTTPException(status_code=401, detail="Sesión expirada.")
        jti = str(payload.get("jti") or "")
        if not jti or _is_jti_revoked(jti):
            raise HTTPException(status_code=401, detail="Sesión revocada.")
        return payload
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Sesión no válida.")


def _should_use_secure_cookie(request: Request) -> bool:
    if os.getenv("AARONFIT_COOKIE_SECURE", "").strip() == "1":
        return True
    if os.getenv("VERCEL", "").strip():
        return True
    xf_proto = (request.headers.get("x-forwarded-proto") or "").lower()
    return request.url.scheme == "https" or xf_proto == "https"


def set_session_cookies(response: Response, request: Request, session_info: Dict[str, Any]) -> None:
    secure = _should_use_secure_cookie(request)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_info["token"],
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=DEFAULT_SESSION_TTL_SEC,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=session_info["csrf_token"],
        httponly=False,
        secure=secure,
        samesite="lax",
        max_age=DEFAULT_SESSION_TTL_SEC,
        path="/",
    )


def clear_session_cookies(response: Response, request: Request) -> None:
    secure = _should_use_secure_cookie(request)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/", samesite="lax", secure=secure)
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/", samesite="lax", secure=secure)


def _validate_csrf_and_origin(request: Request, session_payload: Dict[str, Any]) -> None:
    """Enforces Origin check (when Origin header is sent) + double-submit X-CSRF-Token on unsafe methods."""
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return

    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        allowed = get_allowed_origins()
        req_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
        if origin not in allowed and origin != req_origin:
            raise HTTPException(status_code=403, detail="Origen no autorizado (CSRF).")

    header_csrf = (request.headers.get("x-csrf-token") or "").strip()
    session_csrf = str(session_payload.get("csrf") or "")
    if not header_csrf or not session_csrf or not hmac.compare_digest(header_csrf, session_csrf):
        raise HTTPException(status_code=403, detail="Token CSRF ausente o inválido.")


def get_authenticated_session(request: Request) -> Dict[str, Any]:
    token = request.cookies.get(SESSION_COOKIE_NAME) or ""
    payload = verify_session_token(token)
    _validate_csrf_and_origin(request, payload)
    return payload


def require_authenticated_athlete(request: Request) -> str:
    """
    Reusable FastAPI dependency that enforces authenticated session + CSRF on unsafe methods
    and returns the athlete_id derived strictly from the verified session.
    """
    payload = get_authenticated_session(request)
    return str(payload["sub"])
