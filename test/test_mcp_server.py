"""Local-only authentication and read-only MCP security tests."""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from starlette.testclient import TestClient

from geopulse_mcp.auth import Auth0TokenVerifier
from geopulse_mcp.config import (
    MCPConfig,
    MCPConfigurationError,
    READ_SCOPE,
)
from geopulse_mcp.data_access import (
    MCPDataError,
    RunSnapshot,
    compact_article,
    read_allowlisted_path,
    read_redacted_log,
    redact_payload,
    resolve_run_snapshot,
)
from geopulse_mcp.controls import RequestGuardMiddleware, _safe_log_path
from pipeline.integrity import build_run_manifest
from geopulse_mcp.tools import _fit_response, build_server
from mcp_server import create_app


ISSUER = "https://geopulse-test.us.auth0.com/"
AUDIENCE = "https://testserver/mcp"


def _config(**overrides):
    values = {
        "issuer_url": ISSUER,
        "audience": AUDIENCE,
        "host": "127.0.0.1",
        "port": 8000,
        "allowed_hosts": ("testserver",),
        "allowed_origins": ("https://chatgpt.com",),
        "max_response_bytes": 256 * 1024,
        "max_page_size": 100,
        "request_timeout_seconds": 30,
        "rate_limit_per_minute": 120,
    }
    values.update(overrides)
    return MCPConfig(**values)


class StaticVerifier:
    def __init__(self, *, scopes=(READ_SCOPE,), valid_tokens=("valid-token",)):
        self.scopes = list(scopes)
        self.valid_tokens = set(valid_tokens)

    async def verify_token(self, token):
        if token not in self.valid_tokens:
            return None
        return AccessToken(
            token=token,
            client_id="test-client",
            scopes=self.scopes,
            resource=AUDIENCE,
            subject="test-user",
        )


class MCPConfigTests(unittest.TestCase):
    def test_missing_auth0_configuration_fails_closed(self):
        with self.assertRaisesRegex(MCPConfigurationError, "AUTH0_ISSUER_URL"):
            MCPConfig.from_env({})

    def test_requires_exact_issuer_slash_and_canonical_mcp_audience(self):
        base = {
            "AUTH0_ISSUER_URL": ISSUER,
            "AUTH0_AUDIENCE": AUDIENCE,
        }
        self.assertEqual(
            MCPConfig.from_env(base).audience,
            AUDIENCE,
        )
        with self.assertRaisesRegex(MCPConfigurationError, "trailing slash"):
            MCPConfig.from_env({
                **base,
                "AUTH0_ISSUER_URL": ISSUER.rstrip("/"),
            })
        with self.assertRaisesRegex(MCPConfigurationError, "exactly in /mcp"):
            MCPConfig.from_env({
                **base,
                "AUTH0_AUDIENCE": AUDIENCE + "/",
            })
        with self.assertRaisesRegex(MCPConfigurationError, "must include"):
            MCPConfig.from_env({
                **base,
                "MCP_ALLOWED_HOSTS": "another.example",
            })

    def test_bounds_configuration_values(self):
        base = {
            "AUTH0_ISSUER_URL": ISSUER,
            "AUTH0_AUDIENCE": AUDIENCE,
        }
        with self.assertRaisesRegex(MCPConfigurationError, "MCP_MAX_PAGE_SIZE"):
            MCPConfig.from_env({**base, "MCP_MAX_PAGE_SIZE": "101"})
        with self.assertRaisesRegex(MCPConfigurationError, "MCP_MAX_RESPONSE_BYTES"):
            MCPConfig.from_env({**base, "MCP_MAX_RESPONSE_BYTES": "100"})
        with self.assertRaisesRegex(MCPConfigurationError, "MCP_PORT"):
            MCPConfig.from_env({**base, "MCP_PORT": "70000"})


class Auth0TokenVerifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        cls.retired_private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )

    def _verifier(self):
        jwks = Mock()
        jwks.get_signing_key_from_jwt.return_value = SimpleNamespace(
            key=self.private_key.public_key()
        )
        return Auth0TokenVerifier(
            ISSUER,
            AUDIENCE,
            jwks_client=jwks,
        )

    def _token(self, *, private_key=None, kid="local-test", **overrides):
        now = int(datetime.now(timezone.utc).timestamp())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "auth0|local-test",
            "iat": now,
            "exp": now + 300,
            "scope": READ_SCOPE,
            "azp": "local-test-client",
        }
        claims.update(overrides)
        return jwt.encode(
            claims,
            private_key or self.private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    def test_accepts_valid_auth0_style_token_without_network(self):
        verifier = self._verifier()
        token = self._token()
        result = asyncio.run(verifier.verify_token(token))
        self.assertIsNotNone(result)
        self.assertEqual(result.resource, AUDIENCE)
        self.assertIn(READ_SCOPE, result.scopes)
        verifier._jwks_client.get_signing_key_from_jwt.assert_called_once_with(token)

    def test_rejects_expired_wrong_issuer_wrong_audience_and_oversized_tokens(self):
        verifier = self._verifier()
        now = int(datetime.now(timezone.utc).timestamp())
        bad_tokens = (
            self._token(exp=now - 60),
            self._token(iss="https://wrong.example/"),
            self._token(aud="https://wrong.example/mcp"),
            "x" * 16_385,
        )
        for token in bad_tokens:
            with self.subTest(token=token[:24]):
                self.assertIsNone(asyncio.run(verifier.verify_token(token)))

    def test_recovers_after_jwks_rotation_and_rejects_retired_key(self):
        class RotatingMockJWKSClient:
            def __init__(self, cached_keys, published_keys):
                self.cached_keys = cached_keys
                self.published_keys = published_keys
                self.refresh_count = 0

            def get_signing_key_from_jwt(self, token):
                kid = jwt.get_unverified_header(token).get("kid")
                if kid not in self.cached_keys:
                    self.refresh_count += 1
                    self.cached_keys = self.published_keys
                key = self.cached_keys.get(kid)
                if key is None:
                    raise PyJWKClientError(f"No signing key for kid {kid}")
                return SimpleNamespace(key=key)

        retired_kid = "retired-key"
        rotated_kid = "rotated-key"
        jwks = RotatingMockJWKSClient(
            cached_keys={
                retired_kid: self.retired_private_key.public_key(),
            },
            published_keys={
                rotated_kid: self.private_key.public_key(),
            },
        )
        verifier = Auth0TokenVerifier(
            ISSUER,
            AUDIENCE,
            jwks_client=jwks,
        )
        rotated_token = self._token(kid=rotated_kid)
        retired_token = self._token(
            private_key=self.retired_private_key,
            kid=retired_kid,
        )

        rotated_result = asyncio.run(verifier.verify_token(rotated_token))
        self.assertIsNotNone(rotated_result)
        self.assertEqual(rotated_result.subject, "auth0|local-test")
        self.assertEqual(jwks.refresh_count, 1)

        self.assertIsNone(asyncio.run(verifier.verify_token(retired_token)))
        self.assertEqual(jwks.refresh_count, 2)


class MCPHTTPTests(unittest.TestCase):
    def setUp(self):
        self.app, self.server = create_app(
            _config(),
            token_verifier=StaticVerifier(),
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    def tearDown(self):
        self.client.__exit__(None, None, None)

    def _rpc(self, method, *, token=None, params=None, request_id=1):
        headers = dict(self.headers)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            },
        )

    def test_auth_challenge_and_protected_resource_metadata(self):
        response = self._rpc("initialize")
        self.assertEqual(response.status_code, 401)
        self.assertIn("oauth-protected-resource/mcp", response.headers["www-authenticate"])
        self.assertIn(READ_SCOPE, response.headers["www-authenticate"])

        metadata = self.client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(metadata.status_code, 200)
        self.assertEqual(metadata.json()["resource"], AUDIENCE)
        self.assertEqual(metadata.json()["authorization_servers"], [ISSUER])
        self.assertEqual(metadata.json()["scopes_supported"], [READ_SCOPE])
        mcp_get = self.client.get("/mcp")
        self.assertEqual(mcp_get.status_code, 405)
        self.assertEqual(mcp_get.headers["allow"], "POST")
        # Non-MCP paths are handled by the loopback admin server started by main().
        self.assertEqual(self.client.get("/").status_code, 502)
        self.assertEqual(self.client.get("/api/state").status_code, 502)

    def test_invalid_token_fails_and_valid_token_lists_tools_and_calls_one(self):
        invalid = self._rpc("tools/list", token="bad-token")
        self.assertEqual(invalid.status_code, 401)

        initialized = self._rpc(
            "initialize",
            token="valid-token",
            params={
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "local-test", "version": "1"},
            },
            request_id=2,
        )
        self.assertEqual(initialized.status_code, 200, initialized.text)
        listed = self._rpc("tools/list", token="valid-token", request_id=3)
        self.assertEqual(listed.status_code, 200, listed.text)
        tools = listed.json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        self.assertEqual(names, {
            "get_server_status",
            "get_pipeline_status",
            "get_pipeline_history",
            "get_pipeline_config",
            "get_pipeline_statistics",
            "get_recent_logs",
            "get_error_logs",
            "search_logs",
            "get_stage_logs",
            "list_artifacts",
            "get_artifact",
            "get_artifact_summary",
            "compare_artifacts",
            "validate_artifacts",
            "get_articles",
            "get_clustered_events",
            "get_event_details",
            "get_event_relationships",
            "get_geocoding_failures",
            "get_review_decisions",
            "get_related_stocks",
            "get_data_quality_report",
            "get_project_structure",
            "read_source_file",
            "search_source_code",
            "get_git_status",
            "get_git_history",
            "get_git_diff",
        })
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])

        called = self._rpc(
            "tools/call",
            token="valid-token",
            params={"name": "get_server_status", "arguments": {}},
            request_id=4,
        )
        self.assertEqual(called.status_code, 200, called.text)
        result = called.json()["result"]
        self.assertFalse(result.get("isError", False))
        tool_output = json.loads(result["content"][0]["text"])
        self.assertIn("cpu_count", tool_output)

    def test_token_without_required_scope_is_forbidden(self):
        app, _ = create_app(
            _config(),
            token_verifier=StaticVerifier(scopes=["openid"]),
        )
        with TestClient(app) as client:
            response = client.post(
                "/mcp",
                headers={
                    **self.headers,
                    "Authorization": "Bearer valid-token",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                },
            )
        self.assertEqual(response.status_code, 403)

    def test_oversized_request_body_is_rejected(self):
        response = self.client.post(
            "/mcp",
            headers={
                **self.headers,
                "Authorization": "Bearer valid-token",
            },
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                    "extra": "x" * (300 * 1024),
                },
            },
        )
        self.assertEqual(response.status_code, 413)

    def test_read_only_annotations_are_present_on_all_registered_tools(self):
        tools = asyncio.run(self.server.list_tools())
        self.assertEqual(len(tools), 28)
        self.assertTrue(all(tool.annotations.read_only_hint for tool in tools))
        self.assertTrue(all(not tool.annotations.destructive_hint for tool in tools))


class MCPDataAccessTests(unittest.TestCase):
    def test_run_id_path_traversal_is_rejected(self):
        with self.assertRaisesRegex(MCPDataError, "invalid format"):
            resolve_run_snapshot("../.env")

    def test_article_body_is_omitted_and_sensitive_fields_are_masked(self):
        article = {
            "uuid": "article-1",
            "title": "A test",
            "publisher": "Example",
            "body": "long article body",
            "email": "person@example.com",
            "phone": "+1 415 555 0100",
            "original_url": "https://news.example/story?access_token=secret&source=rss",
        }
        compact = compact_article(article)
        self.assertNotIn("body", compact)
        self.assertNotIn("email", compact)
        self.assertNotIn("phone", compact)
        self.assertNotIn("secret", compact["original_url"])
        self.assertIn("source=rss", compact["original_url"])

        sensitive = redact_payload({
            "api_key": "sk-test-secret",
            "Authorization": "Bearer eyJtest",
            "contact_email": "person@example.com",
            "database_url": "postgresql://user:password@db.example/geopulse",
            "text": "email person@example.com and phone +1 415 555 0100",
        })
        self.assertEqual(sensitive["api_key"], "[REDACTED]")
        self.assertEqual(sensitive["Authorization"], "[REDACTED]")
        self.assertEqual(sensitive["database_url"], "[REDACTED]")
        self.assertNotIn("person@example.com", json.dumps(sensitive))
        self.assertNotIn("+1 415 555 0100", json.dumps(sensitive))
        self.assertNotIn("user:password@", json.dumps(sensitive))
        self.assertNotIn("PRIVATE KEY", redact_payload(
            "-----BEGIN RSA PRIVATE KEY-----secret-----END RSA PRIVATE KEY-----"
        ))

    def test_source_path_allowlist_rejects_traversal_and_symlink(self):
        with self.assertRaises(MCPDataError):
            read_allowlisted_path("mcp:../../.env")

        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as outside_temp:
            root = Path(temp)
            outside = Path(outside_temp) / "mcp-outside-secret.txt"
            outside.write_text("not exposed", encoding="utf-8")
            (root / "mcp_server.py").symlink_to(outside)
            with patch("geopulse_mcp.data_access.admin_server.ROOT_DIR", root):
                with self.assertRaises(MCPDataError):
                    read_allowlisted_path("mcp:mcp_server.py")
            outside.unlink(missing_ok=True)

    def test_mcp_source_files_are_allowlisted_and_read_only(self):
        source = read_allowlisted_path("mcp:geopulse_mcp/config.py")
        self.assertEqual(source["path"], "geopulse_mcp/config.py")
        self.assertIn("MCPConfig", source["content"])
        self.assertGreater(source["line_count"], 10)

    def test_logs_are_allowlisted_and_credential_redacted(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "mcp-test.log"
            log_path.write_text(
                "Bearer private-token\ncontact dev@example.com\n",
                encoding="utf-8",
            )
            with (
                patch("geopulse_mcp.data_access.admin_server.LOG_DIR", Path(temp)),
                patch(
                    "geopulse_mcp.data_access.admin_server.LOG_FILE_CATALOG",
                    [{"id": "test-log", "filename": "mcp-test.log", "label": "test"}],
                ),
            ):
                result = read_redacted_log("test-log")
                self.assertIn("Bearer [REDACTED]", result["lines"][0])
                self.assertNotIn("dev@example.com", result["lines"][1])
                with self.assertRaises(MCPDataError):
                    read_redacted_log("../secrets")

    def test_published_run_manifest_is_verified_and_tampering_is_detected(self):
        run_id = "fixture-run"
        with tempfile.TemporaryDirectory() as temp:
            runs_dir = Path(temp) / "runs"
            run_dir = runs_dir / run_id
            run_dir.mkdir(parents=True)
            artifact = run_dir / "news.json"
            artifact.write_text(json.dumps([{"uuid": "a"}]), encoding="utf-8")
            manifest = build_run_manifest(run_dir, run_id)
            (run_dir / "manifest.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )
            with patch("geopulse_mcp.data_access.admin_server.RUNS_DIR", runs_dir):
                snapshot = resolve_run_snapshot(run_id)
                self.assertEqual(snapshot.run_id, run_id)
                server = build_server(_config(), token_verifier=StaticVerifier())
                history = asyncio.run(server.call_tool(
                    "get_pipeline_history",
                    {"limit": 5, "offset": 0},
                ))
                history_payload = json.loads(history.content[0].text)
                self.assertEqual(history_payload["items"][0]["run_id"], run_id)
                artifact.write_text(json.dumps([{"uuid": "changed"}]), encoding="utf-8")
                with self.assertRaisesRegex(MCPDataError, "integrity check failed"):
                    resolve_run_snapshot(run_id)

    def test_response_cap_trims_arrays_then_returns_bounded_error(self):
        result = _fit_response({"items": [{"value": "x" * 100} for _ in range(100)]}, 300)
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(encoded), 300)
        self.assertTrue(result.get("response_truncated") or "error" in result)
        nested = _fit_response(
            {"items": [{"details": ["a" * 300, "b" * 300]} for _ in range(20)]},
            300,
        )
        self.assertLessEqual(
            len(json.dumps(nested, ensure_ascii=False).encode("utf-8")),
            300,
        )
        text = _fit_response({"content": "x" * 5000}, 300)
        self.assertLessEqual(
            len(json.dumps(text, ensure_ascii=False).encode("utf-8")),
            300,
        )

    def test_article_pagination_and_missing_relationships_are_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            articles = [
                {"uuid": "a", "title": "First", "publisher": "One", "body": "private body"},
                {"uuid": "b", "title": "Second", "publisher": "Two", "body": "private body"},
                {"uuid": "c", "title": "Third", "publisher": "Two", "body": "private body"},
            ]
            (directory / "news.json").write_text(json.dumps(articles), encoding="utf-8")
            event = {
                "event_id": "event-1",
                "title": "Example event",
                "summary": "A short example.",
                "article_count": 1,
                "entities": [{"name": "Example Organization", "label": "ORG"}],
                "articles": [articles[0]],
            }
            (directory / "entity_enriched_events.json").write_text(
                json.dumps([event]),
                encoding="utf-8",
            )
            snapshot = RunSnapshot(
                "fixture-run",
                directory,
                build_run_manifest(directory, "fixture-run"),
                "published",
            )
            with patch("geopulse_mcp.tools.resolve_run_snapshot", return_value=snapshot):
                server = build_server(_config(), token_verifier=StaticVerifier())
                page = asyncio.run(server.call_tool(
                    "get_articles",
                    {"limit": 1, "offset": 1},
                ))
                result = json.loads(page.content[0].text)
                self.assertEqual(result["items"][0]["uuid"], "b")
                self.assertEqual(result["pagination"]["total"], 3)
                self.assertNotIn("body", page.content[0].text)

                artifact_page = asyncio.run(server.call_tool(
                    "get_artifact",
                    {"artifact_id": "news", "limit": 1, "offset": 0},
                ))
                artifact_result = json.loads(artifact_page.content[0].text)
                self.assertEqual(artifact_result["artifact"]["id"], "news")
                self.assertEqual(artifact_result["items"][0]["uuid"], "a")

                event_result = asyncio.run(server.call_tool(
                    "get_event_details",
                    {"event_id": "event-1", "article_limit": 1},
                ))
                details = json.loads(event_result.content[0].text)
                self.assertEqual(details["event"]["event_id"], "event-1")
                self.assertEqual(details["articles"]["total"], 1)
                self.assertNotIn("body", event_result.content[0].text)

                missing = asyncio.run(server.call_tool(
                    "get_event_relationships",
                    {"limit": 5, "offset": 0},
                ))
                missing_payload = json.loads(missing.content[0].text)
                self.assertFalse(missing_payload["available"])

                with self.assertRaises(UnexpectedToolError):
                    asyncio.run(server.call_tool(
                        "get_articles",
                        {"limit": 101, "offset": 0},
                    ))


class MCPRequestGuardTests(unittest.TestCase):
    def test_request_log_path_does_not_preserve_arbitrary_path_segments(self):
        self.assertEqual(_safe_log_path("/mcp"), "/mcp")
        self.assertEqual(_safe_log_path("/mcp/secret-token"), "[other]")

    def test_health_summary_tracks_normal_and_repeated_failures_without_identity_data(self):
        async def response_app(scope, receive, send):
            await send({
                "type": "http.response.start",
                "status": scope["fixture_status"],
                "headers": [],
            })
            await send({"type": "http.response.body", "body": b""})

        middleware = RequestGuardMiddleware(
            response_app,
            rate_limit_per_minute=100,
            timeout_seconds=1,
        )

        async def exercise_requests():
            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                return None

            for status in [200] + [401] * 5 + [403] * 5 + [503] * 5:
                await middleware(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/mcp/private-user-path",
                        "client": ("198.51.100.42", 443),
                        "headers": [
                            (b"authorization", b"Bearer fixture-secret-token"),
                        ],
                        "fixture_status": status,
                    },
                    receive,
                    send,
                )
            return await middleware.health_summary()

        with self.assertLogs("geopulse.mcp.http", level="WARNING") as captured:
            summary = asyncio.run(exercise_requests())

        self.assertEqual(summary["counts"]["2xx"], 1)
        self.assertEqual(summary["counts"]["401"], 5)
        self.assertEqual(summary["counts"]["403"], 5)
        self.assertEqual(summary["counts"]["5xx"], 5)
        self.assertEqual(
            summary["alerts"],
            {"401": True, "403": True, "5xx": True},
        )
        self.assertEqual(len(captured.records), 3)
        self.assertTrue(all("category=" in record.getMessage() for record in captured.records))

        # The limiter stores only an opaque digest; outcomes and warnings contain
        # fixed status categories, never request identity or authorization data.
        self.assertNotIn("198.51.100.42", repr(middleware._requests))
        self.assertNotIn("fixture-secret-token", repr(middleware._outcomes))
        self.assertNotIn("198.51.100.42", "\n".join(captured.output))
        self.assertNotIn("fixture-secret-token", "\n".join(captured.output))
        self.assertLessEqual(len(middleware._outcomes), middleware._outcomes.maxlen)
        self.assertEqual(middleware._outcomes.maxlen, 10_000)

    def test_rate_limit_and_timeout_are_enforced(self):
        middleware = RequestGuardMiddleware(
            app=lambda scope, receive, send: None,
            rate_limit_per_minute=1,
            timeout_seconds=1,
        )
        async def check_rate_limit():
            return (
                await middleware._allowed("client", 0),
                await middleware._allowed("client", 1),
            )

        self.assertEqual(asyncio.run(check_rate_limit()), (True, False))

        async def slow_app(scope, receive, send):
            await asyncio.sleep(0.05)

        async def run_timeout_check():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            guard = RequestGuardMiddleware(
                slow_app,
                rate_limit_per_minute=10,
                timeout_seconds=0.001,
            )
            await guard(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/slow",
                    "client": ("test-client", 1234),
                },
                receive,
                send,
            )
            return messages

        messages = asyncio.run(run_timeout_check())
        self.assertEqual(messages[0]["status"], 504)


if __name__ == "__main__":
    unittest.main()
