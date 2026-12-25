"""Assembles the whole service: REST API + MCP server at /mcp + the Genie web app, in one process."""
from __future__ import annotations

import contextlib
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, service
from .api import bearer_token
from .catalog import get_catalog
from .db import get_db
from .mcp_server import current_user, mcp

STATIC = Path(__file__).parent / "static"


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    get_catalog()
    get_db()
    async with mcp.session_manager.run():          # the MCP transport needs its task group running
        yield


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"], expose_headers=["Mcp-Session-Id"])   # bearer auth, no cookies


@app.exception_handler(service.DomainError)
async def domain_error_handler(_: Request, exc: service.DomainError):
    return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message, "hint": exc.hint}})


@app.get("/healthz")
def healthz():
    return {"ok": True, "restaurants": len(get_catalog().restaurants), "dishes": len(get_catalog().dishes)}


app.include_router(api.router)

try:                                               # the chat agent is added in a later step of the build
    from .agent.routes import router as chat_router
    app.include_router(chat_router)
except ImportError:
    pass


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/g/{code}", include_in_schema=False)
def group_page(code: str):
    return FileResponse(STATIC / "group.html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/", mcp.streamable_http_app())          # last: serves /mcp for everything the routes above did not match


class McpBearerGate:
    """ASGI middleware: /mcp requires 'Authorization: Bearer <token>' and tells the tools WHO is calling."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp" and scope["method"] != "OPTIONS":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            user = service.user_from_token(bearer_token(headers.get("authorization")))
            if user is None:
                body = b'{"error":{"code":"UNAUTHENTICATED","message":"Send Authorization: Bearer <token>. Get a test token from POST /api/eval/token."}}'
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"), (b"www-authenticate", b'Bearer realm="twiggy"'),
                    (b"access-control-allow-origin", b"*")]})
                await send({"type": "http.response.body", "body": body})
                return
            reset = current_user.set(user)
            try:
                await self.inner(scope, receive, send)
            finally:
                current_user.reset(reset)
            return
        await self.inner(scope, receive, send)


asgi = McpBearerGate(app)     # run with: uvicorn app.main:asgi
