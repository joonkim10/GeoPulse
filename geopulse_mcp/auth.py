"""Auth0 JWT verification for the MCP resource server."""

import asyncio
import logging
from threading import Lock

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError
from mcp.server.auth.provider import AccessToken, TokenVerifier

from geopulse_mcp.config import READ_SCOPE


LOGGER = logging.getLogger("geopulse.mcp.auth")


class Auth0TokenVerifier(TokenVerifier):
    """Verify Auth0 RS256 access tokens for one MCP API audience."""

    def __init__(self, issuer_url, audience, jwks_client=None):
        self.issuer_url = issuer_url
        self.audience = audience
        self.jwks_url = f"{issuer_url.rstrip('/')}/.well-known/jwks.json"
        self._jwks_client = jwks_client
        self._jwks_lock = Lock()

    def _client(self):
        if self._jwks_client is not None:
            return self._jwks_client
        with self._jwks_lock:
            if self._jwks_client is None:
                self._jwks_client = PyJWKClient(
                    self.jwks_url,
                    cache_keys=True,
                    timeout=5,
                )
        return self._jwks_client

    async def verify_token(self, token: str) -> AccessToken | None:
        if not isinstance(token, str) or not token or len(token) > 16_384:
            return None
        try:
            signing_key = await asyncio.to_thread(
                self._client().get_signing_key_from_jwt,
                token,
            )
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer_url,
                leeway=30,
                options={
                    "require": ["exp", "iat", "iss", "sub", "aud"],
                },
            )
            raw_scopes = claims.get("scope", "")
            if isinstance(raw_scopes, str):
                scopes = raw_scopes.split()
            elif isinstance(raw_scopes, list):
                scopes = [scope for scope in raw_scopes if isinstance(scope, str)]
            else:
                scopes = []

            subject = claims.get("sub")
            if not isinstance(subject, str) or not subject:
                return None

            token_audiences = claims.get("aud")
            if isinstance(token_audiences, str):
                token_audiences = [token_audiences]
            if not isinstance(token_audiences, list):
                return None
            token_resource = (
                self.audience
                if self.audience in token_audiences
                else None
            )
            if token_resource is None:
                return None

            client_id = claims.get("azp") or claims.get("client_id")
            if not isinstance(client_id, str) or not client_id:
                client_id = "auth0-client"

            return AccessToken(
                token=token,
                client_id=client_id,
                scopes=scopes,
                expires_at=int(claims["exp"]),
                resource=token_resource,
                subject=subject,
                claims={
                    "iss": self.issuer_url,
                    "aud": self.audience,
                    "scope": scopes,
                },
            )
        except (PyJWTError, PyJWKClientError, OSError, TimeoutError) as error:
            LOGGER.info(
                "Rejected MCP bearer token (%s)",
                type(error).__name__,
            )
            return None
        except Exception as error:
            # Network adapters and malformed JWKS responses can use provider-specific
            # exceptions. Keep the failure closed without logging token data.
            LOGGER.warning(
                "Auth0 token verification failed (%s)",
                type(error).__name__,
            )
            return None


def required_scope():
    """Return the one read-only scope required by all tools."""
    return READ_SCOPE
