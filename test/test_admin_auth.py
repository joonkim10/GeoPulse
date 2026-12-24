"""Offline Auth0 admin authorization and endpoint tests."""

from contextlib import contextmanager
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import admin_server
from geopulse_mcp.admin_auth import (
    ADMIN_SCOPE,
    AdminAuthConfig,
    AdminAuthError,
    auth_required,
    create_password_dashboard_cookie,
    password_auth_configured,
    verify_admin_password,
    verify_admin_token,
    verify_password_dashboard_cookie,
    verify_password_proxy_assertion,
)


ISSUER = "https://geopulse-admin-test.us.auth0.com/"
AUDIENCE = "https://geopulse.example/admin-api"
CLIENT_ID = "admin-client-test"
SUBJECT = "auth0|admin-test"
PASSWORD_SESSION_SECRET = "test-only-session-secret-that-is-at-least-32-bytes"
ADMIN_PASSWORD = "test-only-admin-password"


def password_hash(password=ADMIN_PASSWORD, salt=b"test-salt-123456"):
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=32_768,
        r=8,
        p=1,
        dklen=64,
        maxmem=64 * 1024 * 1024,
    )
    encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    return f"scrypt$32768$8$1${encode(salt)}${encode(digest)}$v1"


PASSWORD_HASH = password_hash()


def password_assertion(secret=PASSWORD_SESSION_SECRET, **changes):
    now = int(__import__("time").time())
    payload = {
        "v": 1,
        "sub": "shared-password-admin",
        "aud": "geopulse-admin-backend",
        "iat": now,
        "exp": now + 60,
        "nonce": "test-nonce",
    }
    payload.update(changes)
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    signature = hmac.new(
        secret.encode(),
        b"geopulse-backend-assertion-v1\n" + encoded.encode(),
        hashlib.sha256,
    ).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return f"{encoded}.{encoded_signature}"


class AdminAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.private_key.public_key()

    def setUp(self):
        self.env = {
            "AUTH0_ISSUER_URL": ISSUER,
            "GEOPULSE_ADMIN_AUDIENCE": AUDIENCE,
            "GEOPULSE_ADMIN_CLIENT_ID": CLIENT_ID,
            "GEOPULSE_ADMIN_SUBJECTS": SUBJECT,
        }
        self.jwks = Mock()
        self.jwks.get_signing_key_from_jwt.return_value = SimpleNamespace(
            key=self.public_key
        )

    def token(self, **changes):
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": SUBJECT,
            "azp": CLIENT_ID,
            "scope": f"openid {ADMIN_SCOPE}",
            "iat": 1_700_000_000,
            "exp": 1_900_000_000,
        }
        claims.update(changes)
        return jwt.encode(claims, self.private_key, algorithm="RS256")

    def test_client_configuration_exposes_only_public_oauth_settings(self):
        config = AdminAuthConfig.from_env(self.env)
        self.assertEqual(config.public_client_config(), {
            "domain": "geopulse-admin-test.us.auth0.com",
            "client_id": CLIENT_ID,
            "audience": AUDIENCE,
            "scope": f"openid profile email {ADMIN_SCOPE}",
            "redirect_uri": "/admin-auth/callback",
        })

    def test_missing_or_invalid_auth_configuration_fails_closed(self):
        with self.assertRaisesRegex(AdminAuthError, "not configured"):
            AdminAuthConfig.from_env({})
        with self.assertRaisesRegex(AdminAuthError, "not configured"):
            AdminAuthConfig.from_env(self.env | {"GEOPULSE_ADMIN_SUBJECTS": ""})
        with self.assertRaisesRegex(AdminAuthError, "not configured"):
            AdminAuthConfig.from_env(
                self.env | {"GEOPULSE_ADMIN_AUDIENCE": "http://example.com"}
            )

    def test_valid_signature_audience_client_scope_and_subject_are_required(self):
        claims = verify_admin_token(
            self.token(), env=self.env, jwks_client=self.jwks
        )
        self.assertEqual(claims["sub"], SUBJECT)

        invalid_claims = (
            {"scope": "openid"},
            {"sub": "auth0|other"},
            {"azp": "different-client", "client_id": "different-client"},
        )
        for invalid in invalid_claims:
            with self.subTest(claims=invalid), self.assertRaises(AdminAuthError) as error:
                verify_admin_token(
                    self.token(**invalid),
                    env=self.env,
                    jwks_client=self.jwks,
                )
            self.assertEqual(error.exception.status, 403)

    def test_wrong_signature_is_denied(self):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        invalid = jwt.encode(
            {
                "iss": ISSUER,
                "aud": AUDIENCE,
                "sub": SUBJECT,
                "azp": CLIENT_ID,
                "scope": ADMIN_SCOPE,
                "iat": 1_700_000_000,
                "exp": 1_900_000_000,
            },
            other_key,
            algorithm="RS256",
        )
        with self.assertRaises(AdminAuthError) as error:
            verify_admin_token(invalid, env=self.env, jwks_client=self.jwks)
        self.assertEqual(error.exception.status, 401)

    def test_backend_api_only_mode_forces_auth_even_if_disabled_elsewhere(self):
        self.assertTrue(auth_required({
            "GEOPULSE_BACKEND_API_ONLY": "1",
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "0",
        }))

    def test_password_proxy_assertion_requires_valid_signature_audience_and_short_expiry(self):
        env = {"GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET}
        now = int(__import__("time").time())
        valid = password_assertion(iat=now, exp=now + 60)
        self.assertEqual(
            verify_password_proxy_assertion(valid, env=env, now_seconds=now)["sub"],
            "shared-password-admin",
        )
        with self.assertRaises(AdminAuthError):
            verify_password_proxy_assertion(
                password_assertion(aud="another-service"), env=env, now_seconds=now
            )
        with self.assertRaises(AdminAuthError):
            verify_password_proxy_assertion(
                password_assertion(v=True), env=env, now_seconds=now
            )
        with self.assertRaises(AdminAuthError):
            verify_password_proxy_assertion(
                password_assertion(exp=now - 1), env=env, now_seconds=now
            )
        with self.assertRaises(AdminAuthError):
            verify_password_proxy_assertion(
                password_assertion(exp=now + 121), env=env, now_seconds=now
            )
        with self.assertRaises(AdminAuthError):
            verify_password_proxy_assertion(valid + "tampered", env=env, now_seconds=now)

    def test_password_session_secret_enables_backend_authentication(self):
        self.assertTrue(auth_required({
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
        }))
        self.assertFalse(auth_required({
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "0",
        }))

    def test_password_hash_verification_and_signed_dashboard_cookie(self):
        env = {
            "GEOPULSE_ADMIN_PASSWORD_HASH": PASSWORD_HASH,
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
        }
        now = int(__import__("time").time())
        self.assertTrue(password_auth_configured(env))
        self.assertTrue(verify_admin_password(ADMIN_PASSWORD, env=env))
        self.assertFalse(verify_admin_password("incorrect", env=env))
        cookie = create_password_dashboard_cookie(
            ADMIN_PASSWORD, env=env, now_seconds=now
        )
        self.assertEqual(
            verify_password_dashboard_cookie(cookie, env=env, now_seconds=now)["aud"],
            "geopulse-dashboard",
        )
        with self.assertRaises(AdminAuthError):
            verify_password_dashboard_cookie(
                cookie + "tampered", env=env, now_seconds=now
            )
        with self.assertRaises(AdminAuthError):
            create_password_dashboard_cookie("incorrect", env=env, now_seconds=now)

    def test_password_auth_rejects_partial_or_unsupported_hash_configuration(self):
        with self.assertRaises(AdminAuthError):
            verify_admin_password(ADMIN_PASSWORD, env={
                "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
            })
        with self.assertRaises(AdminAuthError):
            verify_admin_password(ADMIN_PASSWORD, env={
                "GEOPULSE_ADMIN_PASSWORD_HASH": PASSWORD_HASH,
            })
        with self.assertRaises(AdminAuthError):
            verify_admin_password(ADMIN_PASSWORD, env={
                "GEOPULSE_ADMIN_PASSWORD_HASH": "scrypt$1$1$1$bad$bad$v1",
                "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
            })

    def test_admin_auth_is_required_by_default_and_can_be_explicitly_disabled(self):
        self.assertTrue(auth_required({}))
        self.assertFalse(auth_required({"GEOPULSE_ADMIN_AUTH_REQUIRED": "0"}))


class AdminHTTPAuthTests(unittest.TestCase):
    @contextmanager
    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), admin_server.AdminHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_protected_admin_api_rejects_missing_token_and_accepts_verified_token(self):
        env = {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            "AUTH0_ISSUER_URL": ISSUER,
            "GEOPULSE_ADMIN_AUDIENCE": AUDIENCE,
            "GEOPULSE_ADMIN_CLIENT_ID": CLIENT_ID,
            "GEOPULSE_ADMIN_SUBJECTS": SUBJECT,
        }
        with patch.dict("os.environ", env), patch(
            "admin_server.admin_auth.verify_admin_token",
            return_value={"sub": SUBJECT},
        ) as verify:
            with self.server() as base:
                with self.assertRaises(HTTPError) as denied:
                    urlopen(f"{base}/api/admin/auth/session", timeout=3)
                self.assertEqual(denied.exception.code, 401)

                response = urlopen(Request(
                    f"{base}/api/admin/auth/session",
                    headers={"Authorization": "Bearer test-access-token"},
                ), timeout=3)
                self.assertEqual(
                    json.load(response),
                    {"authenticated": True, "auth_method": "auth0"},
                )
                verify.assert_called_once_with("test-access-token")

    def test_public_auth_config_does_not_require_a_bearer_token(self):
        env = {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            "GEOPULSE_ADMIN_PASSWORD_HASH": PASSWORD_HASH,
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
        }
        with patch.dict("os.environ", env), patch(
            "admin_server.admin_auth.verify_admin_token"
        ) as verify:
            with self.server() as base:
                response = urlopen(f"{base}/api/admin/auth/config", timeout=3)
                config = json.load(response)
                self.assertEqual(config, {
                    "required": True,
                    "password_only": True,
                    "password_enabled": True,
                })
                verify.assert_not_called()

    def test_password_login_sets_http_only_cookie_for_protected_admin_api(self):
        env = {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            "GEOPULSE_ADMIN_PASSWORD_HASH": PASSWORD_HASH,
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
        }
        with patch.dict("os.environ", env, clear=True), patch(
            "admin_server.admin_auth.verify_admin_token"
        ) as verify_auth0:
            with self.server() as base:
                login_url = f"{base}/api/admin/auth/password/login"
                wrong = Request(
                    login_url,
                    data=json.dumps({"password": "wrong"}).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": base,
                    },
                )
                with self.assertRaises(HTTPError) as denied_login:
                    urlopen(wrong, timeout=5)
                self.assertEqual(denied_login.exception.code, 401)

                request = Request(
                    login_url,
                    data=json.dumps({"password": ADMIN_PASSWORD}).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": base,
                    },
                )
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(json.load(response), {
                        "authenticated": True,
                        "auth_method": "password",
                    })
                    cookie_header = response.headers.get("Set-Cookie", "")
                    self.assertIn("HttpOnly", cookie_header)
                    self.assertIn("SameSite=Strict", cookie_header)
                    cookie = cookie_header.split(";", 1)[0]

                session = urlopen(Request(
                    f"{base}/api/admin/auth/session",
                    headers={"Cookie": cookie},
                ), timeout=3)
                self.assertEqual(json.load(session), {
                    "authenticated": True,
                    "auth_method": "password",
                })
                verify_auth0.assert_not_called()

    def test_backend_accepts_only_a_valid_vercel_password_assertion(self):
        env = {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            "GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET": PASSWORD_SESSION_SECRET,
        }
        with patch.dict("os.environ", env, clear=True), patch(
            "admin_server.admin_auth.verify_admin_token"
        ) as verify_auth0:
            with self.server() as base:
                with self.assertRaises(HTTPError) as denied:
                    urlopen(f"{base}/api/admin/auth/session", timeout=3)
                self.assertEqual(denied.exception.code, 401)

                response = urlopen(Request(
                    f"{base}/api/admin/auth/session",
                    headers={
                        "X-GeoPulse-Admin-Session": password_assertion(),
                    },
                ), timeout=3)
                self.assertEqual(json.load(response), {
                    "authenticated": True,
                    "auth_method": "password-proxy",
                })
                verify_auth0.assert_not_called()

                with patch(
                    "admin_server.perform_pod_action",
                    return_value={"action": "start"},
                ) as pod_action:
                    write_response = urlopen(Request(
                        f"{base}/api/admin/runpod/start",
                        data=b"{}",
                        headers={
                            "Content-Type": "application/json",
                            "Origin": base,
                            "X-GeoPulse-Admin-Session": password_assertion(),
                        },
                    ), timeout=3)
                    self.assertEqual(write_response.status, 202)
                    self.assertEqual(json.load(write_response), {"action": "start"})
                    pod_action.assert_called_once_with("start")

                with self.assertRaises(HTTPError) as forged:
                    urlopen(Request(
                        f"{base}/api/admin/auth/session",
                        headers={
                            "X-GeoPulse-Admin-Session": password_assertion()
                            + "tampered",
                        },
                    ), timeout=3)
                self.assertEqual(forged.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
