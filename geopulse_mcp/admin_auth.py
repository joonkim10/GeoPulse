"""Auth0 token and Vercel password-assertion checks for GeoPulse admin APIs."""

from dataclasses import dataclass
from functools import lru_cache
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import urlsplit

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError


ADMIN_SCOPE = "geopulse:admin"
MAX_TOKEN_LENGTH = 16_384
MAX_PASSWORD_ASSERTION_LENGTH = 4096
PASSWORD_ASSERTION_PURPOSE = b"geopulse-backend-assertion-v1\n"
PASSWORD_ASSERTION_MAX_LIFETIME_SECONDS = 120
PASSWORD_DASHBOARD_COOKIE = "geopulse_admin_session"
PASSWORD_DASHBOARD_COOKIE_SECONDS = 8 * 60 * 60
PASSWORD_SCRYPT_N = 32_768
PASSWORD_SCRYPT_R = 8
PASSWORD_SCRYPT_P = 1
PASSWORD_SCRYPT_BYTES = 64
PASSWORD_SCRYPT_MAX_MEMORY = 64 * 1024 * 1024


class AdminAuthError(ValueError):
    """A safe, user-facing authentication or authorization failure."""

    def __init__(self, message, status=401):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AdminAuthConfig:
    issuer_url: str
    audience: str
    client_id: str
    allowed_subjects: tuple[str, ...]

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        issuer = env.get("AUTH0_ISSUER_URL", "").strip()
        audience = env.get("GEOPULSE_ADMIN_AUDIENCE", "").strip()
        client_id = env.get("GEOPULSE_ADMIN_CLIENT_ID", "").strip()
        subjects = tuple(
            item.strip()
            for item in env.get("GEOPULSE_ADMIN_SUBJECTS", "").split(",")
            if item.strip()
        )
        if not issuer.endswith("/"):
            raise AdminAuthError("Admin authentication is not configured", 503)
        _validate_https_url(issuer, require_root=True)
        _validate_https_url(audience)
        if not client_id or len(client_id) > 512:
            raise AdminAuthError("Admin authentication is not configured", 503)
        if not subjects or any(len(subject) > 512 for subject in subjects):
            raise AdminAuthError("Admin authorization is not configured", 503)
        if len(set(subjects)) != len(subjects):
            raise AdminAuthError("Admin authorization is not configured", 503)
        return cls(issuer, audience, client_id, subjects)

    def public_client_config(self):
        return {
            "domain": urlsplit(self.issuer_url).hostname,
            "client_id": self.client_id,
            "audience": self.audience,
            "scope": f"openid profile email {ADMIN_SCOPE}",
            "redirect_uri": "/admin-auth/callback",
        }


def _validate_https_url(value, *, require_root=False):
    if not value:
        raise AdminAuthError("Admin authentication is not configured", 503)
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and (not require_root or parsed.path in ("", "/"))
        )
    except ValueError:
        valid = False
    if not valid:
        raise AdminAuthError("Admin authentication is not configured", 503)


@lru_cache(maxsize=8)
def _jwks_client(issuer_url):
    return PyJWKClient(
        f"{issuer_url.rstrip('/')}/.well-known/jwks.json",
        cache_keys=True,
        timeout=5,
    )


def verify_admin_token(token, *, env=None, jwks_client=None):
    """Verify signature, issuer, audience, trusted client, scope and admin subject."""
    config = AdminAuthConfig.from_env(env)
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise AdminAuthError("Sign in to access the administrator.")
    client = jwks_client or _jwks_client(config.issuer_url)
    try:
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=config.audience,
            issuer=config.issuer_url,
            leeway=30,
            options={"require": ["exp", "iat", "iss", "sub", "aud"]},
        )
    except (PyJWTError, PyJWKClientError, OSError, TimeoutError):
        raise AdminAuthError("Sign in to access the administrator.") from None
    except Exception:
        # Fail closed without logging tokens or provider response bodies.
        raise AdminAuthError("Sign in to access the administrator.") from None

    client_claims = [
        claims[key]
        for key in ("azp", "client_id")
        if isinstance(claims.get(key), str) and claims[key]
    ]
    if config.client_id not in client_claims or any(
        client_id != config.client_id for client_id in client_claims
    ):
        raise AdminAuthError("This account is not authorized to use the administrator.", 403)

    raw_scopes = claims.get("scope", "")
    scopes = (
        raw_scopes.split()
        if isinstance(raw_scopes, str)
        else [scope for scope in raw_scopes if isinstance(scope, str)]
        if isinstance(raw_scopes, list)
        else []
    )
    permissions = claims.get("permissions", [])
    if not isinstance(permissions, list):
        permissions = []
    if ADMIN_SCOPE not in scopes and ADMIN_SCOPE not in permissions:
        raise AdminAuthError("This account is not authorized to use the administrator.", 403)
    if claims.get("sub") not in config.allowed_subjects:
        raise AdminAuthError("This account is not authorized to use the administrator.", 403)
    return claims


def bearer_token(header):
    if not isinstance(header, str):
        return None
    match = re.fullmatch(r"Bearer\s+(\S+)", header.strip(), re.IGNORECASE)
    return match.group(1) if match else None


def _decode_base64url(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return None
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        return None


def _password_auth_config(env=None):
    env = os.environ if env is None else env
    password_hash = env.get("GEOPULSE_ADMIN_PASSWORD_HASH", "").strip()
    secret = env.get("GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET", "").strip()
    if not password_hash and not secret:
        return None
    if not password_hash or len(secret.encode("utf-8")) < 32:
        raise AdminAuthError("Password authentication is not configured", 503)

    parts = password_hash.split("$")
    if (
        len(parts) != 7
        or parts[0] != "scrypt"
        or parts[1] != str(PASSWORD_SCRYPT_N)
        or parts[2] != str(PASSWORD_SCRYPT_R)
        or parts[3] != str(PASSWORD_SCRYPT_P)
        or parts[6] != "v1"
    ):
        raise AdminAuthError("Password authentication is not configured", 503)
    salt = _decode_base64url(parts[4])
    expected = _decode_base64url(parts[5])
    if salt is None or len(salt) != 16 or expected is None or len(expected) != PASSWORD_SCRYPT_BYTES:
        raise AdminAuthError("Password authentication is not configured", 503)
    return {"salt": salt, "expected": expected, "secret": secret}


def password_auth_configured(env=None):
    try:
        return _password_auth_config(env) is not None
    except AdminAuthError:
        return False


def verify_admin_password(password, *, env=None):
    config = _password_auth_config(env)
    if config is None:
        raise AdminAuthError("Password authentication is not configured", 503)
    if not isinstance(password, str) or len(password.encode("utf-8")) > 512:
        return False
    try:
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=config["salt"],
            n=PASSWORD_SCRYPT_N,
            r=PASSWORD_SCRYPT_R,
            p=PASSWORD_SCRYPT_P,
            dklen=PASSWORD_SCRYPT_BYTES,
            maxmem=PASSWORD_SCRYPT_MAX_MEMORY,
        )
    except (ValueError, MemoryError):
        raise AdminAuthError("Password verification is unavailable", 503) from None
    return hmac.compare_digest(derived, config["expected"])


def create_password_dashboard_cookie(password, *, env=None, now_seconds=None):
    config = _password_auth_config(env)
    if config is None:
        raise AdminAuthError("Password authentication is not configured", 503)
    if not verify_admin_password(password, env=env):
        raise AdminAuthError("Incorrect administrator password.", 401)
    now = int(time.time()) if now_seconds is None else int(now_seconds)
    payload = {
        "v": 1,
        "sub": "shared-password-admin",
        "aud": "geopulse-dashboard",
        "iat": now,
        "exp": now + PASSWORD_DASHBOARD_COOKIE_SECONDS,
        "nonce": secrets.token_urlsafe(16),
    }
    encoded_payload = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).decode("ascii").rstrip("=")
    signature = hmac.new(
        config["secret"].encode("utf-8"),
        b"geopulse-dashboard-cookie-v1\n" + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"{encoded_payload}.{encoded_signature}"


def verify_password_dashboard_cookie(token, *, env=None, now_seconds=None):
    config = _password_auth_config(env)
    if config is None:
        raise AdminAuthError("Password authentication is not configured", 503)
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise AdminAuthError("Sign in to access the administrator.")
    parts = token.split(".")
    if len(parts) != 2:
        raise AdminAuthError("Sign in to access the administrator.")
    encoded_payload, encoded_signature = parts
    payload_bytes = _decode_base64url(encoded_payload)
    supplied_signature = _decode_base64url(encoded_signature)
    if (
        payload_bytes is None
        or len(payload_bytes) > 2048
        or supplied_signature is None
        or len(supplied_signature) != hashlib.sha256().digest_size
    ):
        raise AdminAuthError("Sign in to access the administrator.")
    expected_signature = hmac.new(
        config["secret"].encode("utf-8"),
        b"geopulse-dashboard-cookie-v1\n" + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise AdminAuthError("Sign in to access the administrator.")
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AdminAuthError("Sign in to access the administrator.") from None
    if not isinstance(payload, dict):
        raise AdminAuthError("Sign in to access the administrator.")

    now = int(time.time()) if now_seconds is None else int(now_seconds)
    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    version = payload.get("v")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version != 1
        or payload.get("sub") != "shared-password-admin"
        or payload.get("aud") != "geopulse-dashboard"
        or not isinstance(issued_at, int)
        or isinstance(issued_at, bool)
        or not isinstance(expires_at, int)
        or isinstance(expires_at, bool)
        or not isinstance(payload.get("nonce"), str)
        or not payload["nonce"]
        or len(payload["nonce"]) > 128
        or issued_at > now + 30
        or expires_at <= now
        or expires_at <= issued_at
        or expires_at - issued_at > PASSWORD_DASHBOARD_COOKIE_SECONDS
    ):
        raise AdminAuthError("Sign in to access the administrator.")
    return payload


def verify_password_proxy_assertion(assertion, *, env=None, now_seconds=None):
    """Verify a short-lived assertion signed by the Vercel admin gateway."""
    env = os.environ if env is None else env
    secret = env.get("GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET", "").strip()
    if len(secret.encode("utf-8")) < 32:
        raise AdminAuthError("Password authentication is not configured", 503)
    if (
        not isinstance(assertion, str)
        or not assertion
        or len(assertion) > MAX_PASSWORD_ASSERTION_LENGTH
    ):
        raise AdminAuthError("Sign in to access the administrator.")

    parts = assertion.split(".")
    if len(parts) != 2:
        raise AdminAuthError("Sign in to access the administrator.")
    encoded_payload, encoded_signature = parts
    supplied_signature = _decode_base64url(encoded_signature)
    payload_bytes = _decode_base64url(encoded_payload)
    if (
        supplied_signature is None
        or len(supplied_signature) != hashlib.sha256().digest_size
        or payload_bytes is None
        or len(payload_bytes) > 2048
    ):
        raise AdminAuthError("Sign in to access the administrator.")

    expected_signature = hmac.new(
        secret.encode("utf-8"),
        PASSWORD_ASSERTION_PURPOSE + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise AdminAuthError("Sign in to access the administrator.")

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AdminAuthError("Sign in to access the administrator.") from None
    if not isinstance(payload, dict):
        raise AdminAuthError("Sign in to access the administrator.")

    now = int(time.time()) if now_seconds is None else int(now_seconds)
    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    version = payload.get("v")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version != 1
        or payload.get("sub") != "shared-password-admin"
        or payload.get("aud") != "geopulse-admin-backend"
        or not isinstance(issued_at, int)
        or isinstance(issued_at, bool)
        or not isinstance(expires_at, int)
        or isinstance(expires_at, bool)
        or not isinstance(payload.get("nonce"), str)
        or not payload["nonce"]
        or len(payload["nonce"]) > 128
        or issued_at > now + 30
        or expires_at <= now
        or expires_at <= issued_at
        or expires_at - issued_at > PASSWORD_ASSERTION_MAX_LIFETIME_SECONDS
    ):
        raise AdminAuthError("Sign in to access the administrator.")
    return payload


def auth_required(env=None):
    """Require admin authentication unless a trusted dev override disables it."""
    env = os.environ if env is None else env
    backend_only = env.get("GEOPULSE_BACKEND_API_ONLY", "").strip().lower()
    if backend_only in {"1", "true", "yes", "on"}:
        return True
    explicit = env.get("GEOPULSE_ADMIN_AUTH_REQUIRED")
    if explicit is not None:
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    if env.get("GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET", "").strip():
        return True
    return True
