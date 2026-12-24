"""Auth0 token and Vercel password-assertion checks for GeoPulse admin APIs."""

from dataclasses import dataclass
from functools import lru_cache
import base64
import hashlib
import hmac
import json
import os
import re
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
    """Require administrator authentication for protected backend deployments."""
    env = os.environ if env is None else env
    backend_only = env.get("GEOPULSE_BACKEND_API_ONLY", "").strip().lower()
    if backend_only in {"1", "true", "yes", "on"}:
        return True
    explicit = env.get("GEOPULSE_ADMIN_AUTH_REQUIRED")
    if explicit is not None:
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    if env.get("GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET", "").strip():
        return True
    return bool(env.get("K_SERVICE"))
