"""Validated configuration for the GeoPulse MCP resource server."""

from dataclasses import dataclass
import os
import re
from urllib.parse import urlsplit


READ_SCOPE = "geopulse:read"
MCP_PATH = "/mcp"
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_MAX_PAGE_SIZE = 100
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_RATE_LIMIT_PER_MINUTE = 120


class MCPConfigurationError(ValueError):
    """Raised when the MCP server cannot start with secure configuration."""


def _parse_positive_int(env, key, default, maximum):
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise MCPConfigurationError(f"{key} must be an integer") from None
    if value < 1 or value > maximum:
        raise MCPConfigurationError(f"{key} must be between 1 and {maximum}")
    return value


def _valid_https_url(value, key, *, require_root=False):
    if not isinstance(value, str) or not value:
        raise MCPConfigurationError(f"{key} is required")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise MCPConfigurationError(f"{key} must be an absolute HTTPS URL")
    if require_root and parsed.path not in {"", "/"}:
        raise MCPConfigurationError(f"{key} must be the Auth0 issuer root URL")
    return value


def _csv_values(raw):
    return tuple(
        value.strip()
        for value in (raw or "").split(",")
        if value.strip()
    )


@dataclass(frozen=True)
class MCPConfig:
    issuer_url: str
    audience: str
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    allowed_origins: tuple[str, ...]
    max_response_bytes: int
    max_page_size: int
    request_timeout_seconds: int
    rate_limit_per_minute: int

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        issuer = _valid_https_url(
            env.get("AUTH0_ISSUER_URL", "").strip(),
            "AUTH0_ISSUER_URL",
            require_root=True,
        )
        if not issuer.endswith("/"):
            raise MCPConfigurationError(
                "AUTH0_ISSUER_URL must include Auth0's trailing slash"
            )
        audience = _valid_https_url(
            env.get("AUTH0_AUDIENCE", "").strip(),
            "AUTH0_AUDIENCE",
        )
        parsed_audience = urlsplit(audience)
        if parsed_audience.path != MCP_PATH:
            raise MCPConfigurationError(
                "AUTH0_AUDIENCE must match the canonical MCP URL ending exactly in /mcp"
            )
        if parsed_audience.port is not None:
            raise MCPConfigurationError(
                "AUTH0_AUDIENCE must not contain a port"
            )

        host_value = env.get("MCP_HOST", "0.0.0.0").strip() or "0.0.0.0"
        port_value = env.get("MCP_PORT") or env.get("PORT") or "5000"
        try:
            port = int(port_value)
        except (TypeError, ValueError):
            raise MCPConfigurationError("MCP_PORT or PORT must be an integer") from None
        if port < 1 or port > 65535:
            raise MCPConfigurationError("MCP_PORT or PORT must be between 1 and 65535")

        audience_host = parsed_audience.netloc.casefold()
        allowed_hosts = _csv_values(env.get("MCP_ALLOWED_HOSTS"))
        if not allowed_hosts:
            allowed_hosts = (audience_host,)
        if any(
            not re.fullmatch(
                r"(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,247}[A-Za-z0-9])?"
                r"(?::[0-9]{1,5})?",
                item,
            )
            or item.count("*") > 1
            for item in allowed_hosts
        ):
            raise MCPConfigurationError(
                "MCP_ALLOWED_HOSTS may contain only exact hosts or leading *.-wildcards"
            )
        for item in allowed_hosts:
            port_match = re.search(r":(\d+)$", item)
            if port_match and not 1 <= int(port_match.group(1)) <= 65_535:
                raise MCPConfigurationError(
                    "MCP_ALLOWED_HOSTS ports must be between 1 and 65535"
                )
        normalized_hosts = tuple(item.casefold() for item in allowed_hosts)
        if audience_host not in normalized_hosts:
            raise MCPConfigurationError(
                "MCP_ALLOWED_HOSTS must include the AUTH0_AUDIENCE host"
            )

        allowed_origins = _csv_values(
            env.get(
                "MCP_ALLOWED_ORIGINS",
                "https://chatgpt.com,https://chat.openai.com",
            )
        )
        for origin in allowed_origins:
            parsed_origin = urlsplit(origin)
            if (
                parsed_origin.scheme not in {"http", "https"}
                or not parsed_origin.netloc
                or parsed_origin.username is not None
                or parsed_origin.password is not None
                or "*" in parsed_origin.netloc
                or parsed_origin.path not in {"", "/"}
                or parsed_origin.query
                or parsed_origin.fragment
            ):
                raise MCPConfigurationError(
                    "MCP_ALLOWED_ORIGINS entries must be HTTP(S) origins"
                )

        max_response_bytes = _parse_positive_int(
            env,
            "MCP_MAX_RESPONSE_BYTES",
            DEFAULT_MAX_RESPONSE_BYTES,
            1024 * 1024,
        )
        if max_response_bytes < 512:
            raise MCPConfigurationError(
                "MCP_MAX_RESPONSE_BYTES must be between 512 and 1048576"
            )

        return cls(
            issuer_url=issuer,
            audience=audience,
            host=host_value,
            port=port,
            allowed_hosts=normalized_hosts,
            allowed_origins=allowed_origins,
            max_response_bytes=max_response_bytes,
            max_page_size=_parse_positive_int(
                env,
                "MCP_MAX_PAGE_SIZE",
                DEFAULT_MAX_PAGE_SIZE,
                DEFAULT_MAX_PAGE_SIZE,
            ),
            request_timeout_seconds=_parse_positive_int(
                env,
                "MCP_REQUEST_TIMEOUT_SECONDS",
                DEFAULT_REQUEST_TIMEOUT_SECONDS,
                120,
            ),
            rate_limit_per_minute=_parse_positive_int(
                env,
                "MCP_RATE_LIMIT_PER_MINUTE",
                DEFAULT_RATE_LIMIT_PER_MINUTE,
                10_000,
            ),
        )
