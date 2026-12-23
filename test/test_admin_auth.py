"""Offline Auth0 admin authorization and endpoint tests."""

from contextlib import contextmanager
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
    verify_admin_token,
)


ISSUER = "https://geopulse-admin-test.us.auth0.com/"
AUDIENCE = "https://geopulse.example/admin-api"
CLIENT_ID = "admin-client-test"
SUBJECT = "auth0|admin-test"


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
                self.assertEqual(json.load(response), {"authenticated": True})
                verify.assert_called_once_with("test-access-token")

    def test_public_auth_config_does_not_require_a_bearer_token(self):
        env = {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            "AUTH0_ISSUER_URL": ISSUER,
            "GEOPULSE_ADMIN_AUDIENCE": AUDIENCE,
            "GEOPULSE_ADMIN_CLIENT_ID": CLIENT_ID,
            "GEOPULSE_ADMIN_SUBJECTS": SUBJECT,
        }
        with patch.dict("os.environ", env), patch(
            "admin_server.admin_auth.verify_admin_token"
        ) as verify:
            with self.server() as base:
                response = urlopen(f"{base}/api/admin/auth/config", timeout=3)
                config = json.load(response)
                self.assertTrue(config["required"])
                self.assertEqual(config["audience"], AUDIENCE)
                self.assertNotIn("GEOPULSE_ADMIN_SUBJECTS", config)
                verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
