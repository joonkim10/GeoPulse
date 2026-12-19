"""Standalone authenticated Streamable HTTP MCP server for GeoPulse."""

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path

from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

from geopulse_mcp.config import MCPConfig, MCPConfigurationError, MCP_PATH
from geopulse_mcp.controls import RequestGuardMiddleware
from geopulse_mcp.tools import build_server


ROOT_DIR = Path(__file__).resolve().parent
LOG_DIR = ROOT_DIR / "data" / "logs"
LOGGER = logging.getLogger("geopulse.mcp")


def _configure_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not any(
        isinstance(handler, RotatingFileHandler)
        for handler in LOGGER.handlers
    ):
        handler = RotatingFileHandler(
            LOG_DIR / "mcp-server.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)sZ %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        ))
        handler.formatter.converter = __import__("time").gmtime
        LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False

    for name in ("geopulse.mcp.auth", "geopulse.mcp.http"):
        child = logging.getLogger(name)
        child.setLevel(logging.INFO)
        child.propagate = True


def create_app(config=None, token_verifier=None):
    """Build the SDK's Streamable HTTP ASGI app with Auth0 and request limits."""
    config = config or MCPConfig.from_env()
    server = build_server(config, token_verifier=token_verifier)
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        max_request_body_size=256 * 1024,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(config.allowed_hosts),
            allowed_origins=list(config.allowed_origins),
            validate_host=True,
            validate_origin=True,
        ),
        host=config.host,
    )
    app.add_middleware(
        RequestGuardMiddleware,
        rate_limit_per_minute=config.rate_limit_per_minute,
        timeout_seconds=config.request_timeout_seconds,
    )
    return app, server


def main():
    _configure_logging()
    try:
        config = MCPConfig.from_env()
    except MCPConfigurationError as error:
        LOGGER.error("MCP server configuration is incomplete: %s", error)
        raise SystemExit(2) from None

    app, _server = create_app(config)
    LOGGER.info(
        "Starting read-only MCP Streamable HTTP service host=%s port=%s path=%s",
        config.host,
        config.port,
        MCP_PATH,
    )
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        access_log=False,
        log_level=os.environ.get("MCP_LOG_LEVEL", "info").lower(),
        server_header=False,
    )


if __name__ == "__main__":
    main()
