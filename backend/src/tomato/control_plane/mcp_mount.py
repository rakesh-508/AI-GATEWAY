"""Serve the MCP server (tomato.mcp_server) at /mcp on the control plane, for admins only.

A small ASGI middleware instead of app.mount(): a Starlette Mount("/mcp") does not match "/mcp" itself
(only "/mcp/…"), and the admin UI's catch-all route would swallow it. Here, "/mcp" (with or without a
trailing slash) goes to MCP; everything else goes on to the normal app.

Auth: the same admin token as the admin API (Bearer, constant-time compare). The tools are read-only,
but spend and error data are still internal.

Transport: MCP "streamable HTTP" in its simplest form: stateless and plain JSON replies (no SSE),
so it works through Caddy and with several workers, and every request stands alone.
"""

import json
import secrets

from mcp.server.transport_security import TransportSecuritySettings

from tomato.mcp_server.server import build_server

MCP_PATH = "/mcp"


def build_mcp_app(app):
    """→ (mcp_server, asgi_app). Run mcp_server.session_manager.run() in the app's lifespan."""
    mcp = build_server(lambda: app.state.sessionmaker)
    asgi = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, stateless_http=True,
        # DNS-rebinding protection guards servers on localhost without auth; this one requires a Bearer
        # token that a rebinding page can't send, and is reached through Caddy under the public domain.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return mcp, asgi


class McpMount:
    """ASGI middleware: /mcp → MCP (admins only), everything else → the wrapped app."""

    def __init__(self, app, *, mcp_app, settings):
        self.app = app
        self.mcp_app = mcp_app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].rstrip("/") != MCP_PATH:
            return await self.app(scope, receive, send)
        expected = self.settings.admin_token
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = auth.partition(" ")
        if not expected or scheme.lower() != "bearer" or not secrets.compare_digest(token.strip(), expected):
            return await _unauthorized(send, locked=not expected)
        return await self.mcp_app({**scope, "path": MCP_PATH, "raw_path": MCP_PATH.encode()}, receive, send)


async def _unauthorized(send, *, locked: bool) -> None:
    message = "The admin API is locked: set ADMIN_TOKEN." if locked else "MCP needs 'Authorization: Bearer <admin token>'."
    body = json.dumps({"error": {"message": message, "type": "authentication_error",
                                 "code": "admin_disabled" if locked else "invalid_admin_token"}}).encode()
    await send({"type": "http.response.start", "status": 503 if locked else 401,
                "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
    await send({"type": "http.response.body", "body": body})
