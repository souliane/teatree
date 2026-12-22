"""``t3 mcp serve --http HOST:PORT``: the MCP server over Streamable HTTP, behind the configured sign-in mode.

Stateless JSON responses: every request is answered on its own, so each one carries and proves its own caller,
nothing streams through the load balancer, and no session affinity is needed.
"""

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from teatree.mcp.sign_in import SignInCallerMiddleware
from teatree.mcp.signed_token import SignInVerifier

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
# Above a load balancer's usual 600 s keep-alive, so the backend never closes a connection the balancer reuses.
_KEEP_ALIVE_SECONDS = 620


def _healthy(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def http_app(server: MCPServer, verifier: SignInVerifier) -> Starlette:
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        # The caller is proven by a signed token, which a rebinding page cannot forge; the Host is the balancer's.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.router.routes.append(Route(HEALTH_PATH, _healthy, methods=["GET"]))
    app.add_middleware(SignInCallerMiddleware, verifier=verifier, open_paths=frozenset({HEALTH_PATH}))
    return app


def serve_http(server: MCPServer, verifier: SignInVerifier, *, host: str, port: int) -> None:
    uvicorn.run(http_app(server, verifier), host=host, port=port, timeout_keep_alive=_KEEP_ALIVE_SECONDS)
