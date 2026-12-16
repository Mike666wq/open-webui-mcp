from __future__ import annotations

import secrets

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from .client import OpenWebUIClient
from .config import Settings
from .tools import register_all


class BearerGuard:
    """Reject anything that does not carry the exact Bearer token; reject browser-origin requests."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = ("Bearer " + token).encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            if b"origin" in headers or not secrets.compare_digest(
                headers.get(b"authorization", b""), self.expected
            ):
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_app(settings: Settings | None = None, client: OpenWebUIClient | None = None):
    settings = settings or Settings.from_env()
    client = client or OpenWebUIClient(
        settings.openwebui_base_url,
        settings.openwebui_token,
        timeout=settings.request_timeout,
    )
    mcp = FastMCP(
        "Open WebUI",
        stateless_http=True,
        json_response=True,
        log_level="WARNING",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts(),
        ),
    )
    register_all(mcp, client, settings)
    app = mcp.streamable_http_app()
    return BearerGuard(app, settings.mcp_token)
