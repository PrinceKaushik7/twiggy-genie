"""ASGI entrypoint: REST API + MCP endpoint + Genie web UI in one process."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, auth
from .db import init_db
from .guardrails import ProfileError
from .mcp_server import mcp
from .service import TwiggyError

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class McpAuthMiddleware:
    """Reject unauthenticated calls to /mcp with a proper 401 *before* the MCP
    layer sees them, so clients get the standard 'authorise first' signal."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if scope["method"] == "OPTIONS":
                pass
            elif not auth.resolve_token(auth.parse_bearer(headers.get("authorization"))):
                body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
                    "code": -32001,
                    "message": "Unauthorized: send 'Authorization: Bearer <token>'. "
                               "Get a test token with POST /api/eval/token."}}).encode()
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="twiggy"'),
                    (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    async with mcp.session_manager.run():
        yield


def create_app() -> FastAPI:
    app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan,
                  description="Twiggy commerce API, MCP server (/mcp) and Genie agent.")
    app.add_exception_handler(TwiggyError, api.twiggy_handler)
    app.add_exception_handler(ProfileError, api.profile_handler)
    app.include_router(api.router)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    # Streamable-HTTP MCP app exposes exactly one route: /mcp
    app.mount("/", mcp.streamable_http_app())
    app.add_middleware(McpAuthMiddleware)
    return app


app = create_app()
