"""Remote Streamable HTTP wrapper for moodle-student-mcp + WhatsApp live watcher.

Exposes:
  - GET  /health                    -> health check
  - GET  /{MCP_SECRET}/ui           -> Arabic control page (just /ui when running on this computer)
  - ALL  /{MCP_SECRET}/mcp          -> MCP Streamable HTTP endpoint (Claude, n8n, etc.)
  - POST /{MCP_SECRET}/tool/{name}  -> simple JSON tool runner
  - POST /{MCP_SECRET}/watch/check  -> trigger an immediate Moodle check
  - POST /{MCP_SECRET}/watch/test   -> send a test WhatsApp message via CallMeBot
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

# Default timezone before moodle_mcp loads settings
os.environ.setdefault("MOODLE_TIMEZONE", "Asia/Gaza")

from moodle_mcp.server import mcp  # noqa: E402
import moodle_session  # noqa: E402
import watcher  # noqa: E402

SESSION = moodle_session.install()  # web-session cookie instead of the web-service token (also reads .env)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

LOCAL_NAMES = ("127.0.0.1", "localhost")
MCP_SECRET = os.environ.get("MCP_SECRET", "").strip().strip("/")
STRONG_SECRET = len(MCP_SECRET) >= 16 and not MCP_SECRET.startswith("CHANGE_ME")
# Without a long secret the server only listens on this computer.
HOST = os.environ.get("HOST") or ("0.0.0.0" if STRONG_SECRET else "127.0.0.1")
LOCAL = HOST in LOCAL_NAMES


def _fill_missing_secrets() -> None:
    """First local run: create the private link key and notification channel, and keep them in .env."""
    new = {}
    if not STRONG_SECRET:
        new["MCP_SECRET"] = secrets.token_urlsafe(24)
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic or topic.startswith("CHANGE_ME"):
        new["NTFY_TOPIC"] = "moodle-" + secrets.token_hex(10)
    if new:
        moodle_session.save_env(new)


if LOCAL:
    _fill_missing_secrets()
PREFIX = "" if LOCAL else f"/{MCP_SECRET}"

mcp_starlette = mcp.streamable_http_app(
    streamable_http_path=f"{PREFIX}/mcp",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
    host="0.0.0.0",
)


def _extract_text(result: Any) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
        else:
            parts.append(f"[{getattr(block, 'type', 'content')} block]")
    return "\n".join(parts)


async def health(_: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "service": "moodle-remote-mcp",
            "configured": moodle_session.is_configured(),
            "auth": "web-session",
            "watcher_enabled": watcher.is_enabled(),
            "watcher_channels": watcher.active_channels(),
        }
    )


async def call_tool_http(request: Request) -> JSONResponse:
    """Invoke any Moodle MCP tool over plain HTTP JSON."""
    tool_name = request.path_params["tool_name"]
    try:
        body = await request.body()
        args: dict[str, Any] = await request.json() if body else {}
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    try:
        result = await mcp.call_tool(tool_name, args)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    return JSONResponse(
        {
            "tool": tool_name,
            "is_error": bool(getattr(result, "is_error", False)),
            "text": _extract_text(result),
        },
        status_code=500 if getattr(result, "is_error", False) else 200,
    )


async def watch_check(_: Request) -> JSONResponse:
    """Trigger an immediate Moodle diff check."""
    res = await watcher.run_check_once(send_startup_ping=False)
    return JSONResponse(res)


async def watch_test(_: Request) -> JSONResponse:
    """Send a test alert to all configured channels (Telegram, ntfy, and/or WhatsApp)."""
    res = await watcher.send_all(
        "الاتصال يعمل بنجاح — ستصلك التنبيهات هنا تلقائياً عند أي جديد في مساقاتك.",
        title="مراقب المودل — اختبار",
        priority=3,
    )
    ok = bool(res) and any(v.get("ok") for v in res.values())
    return JSONResponse({"ok": ok, "delivery": res}, status_code=200 if ok else 400)


async def ui(_: Request) -> HTMLResponse:
    page = Path(__file__).with_name("ui.html").read_text(encoding="utf-8")
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def avatar(_: Request) -> Response:
    picture = Path(__file__).with_name("avatar.webp")  # replace with your own, or delete
    return FileResponse(picture, media_type="image/webp") if picture.exists() else Response(status_code=404)


async def api_info(request: Request) -> JSONResponse:
    info: dict[str, Any] = {
        "local": LOCAL,
        "configured": moodle_session.is_configured(),
        "username": os.environ.get("MOODLE_USERNAME", ""),
        "has_password": bool(os.environ.get("MOODLE_PASSWORD")),
        "topic": os.environ.get("NTFY_TOPIC", ""),
    }
    if LOCAL:
        info["key"] = os.environ.get("MCP_SECRET", "")
    else:
        info["link"] = f"{str(request.base_url).rstrip('/')}{PREFIX}/mcp"
    return JSONResponse(info)


async def _sign_in() -> JSONResponse:
    try:
        await SESSION.ensure(force=True)
    except moodle_session.SessionError as exc:
        return JSONResponse({"ok": False, "code": exc.code})
    return JSONResponse({"ok": True, "name": SESSION.fullname})


async def api_login(_: Request) -> JSONResponse:
    return await _sign_in()


async def api_account(request: Request) -> JSONResponse:
    """Save the Moodle account to the local .env and try it once. Never available on a hosted server."""
    try:
        body = await request.json()
        user, password = str(body["username"]).strip(), str(body["password"])
        if not user or not password:
            raise ValueError("empty")
        moodle_session.save_env({"MOODLE_USERNAME": user, "MOODLE_PASSWORD": password})
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False, "code": "input"}, status_code=400)
    SESSION.forget_login()
    return await _sign_in()


class LocalOnly(BaseHTTPMiddleware):
    """On this computer: refuse other host names and requests started by other websites."""

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        if host.split(":")[0] not in LOCAL_NAMES or (origin and urlsplit(origin).netloc != host):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return await call_next(request)


@asynccontextmanager
async def lifespan(starlette_app: Starlette):
    task = asyncio.create_task(watcher.watcher_loop())
    if LOCAL and os.environ.get("OPEN_UI") == "1":
        url = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/ui"
        asyncio.get_running_loop().call_later(1.0, webbrowser.open, url)
    try:
        async with mcp_starlette.router.lifespan_context(mcp_starlette):
            yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def home(request: Request) -> Any:
    return RedirectResponse("/ui") if LOCAL else await health(request)


routes = [
    Route("/", home, methods=["GET"]),
    Route("/health", health, methods=["GET"]),
    Route(f"{PREFIX}/tool/{{tool_name}}", call_tool_http, methods=["POST"]),
    Route(f"{PREFIX}/watch/check", watch_check, methods=["POST"]),
    Route(f"{PREFIX}/watch/test", watch_test, methods=["POST"]),
    Route(f"{PREFIX}/ui", ui, methods=["GET"]),
    Route(f"{PREFIX}/avatar", avatar, methods=["GET"]),
    Route(f"{PREFIX}/api/info", api_info, methods=["GET"]),
    Route(f"{PREFIX}/api/login", api_login, methods=["POST"]),
    *([Route("/api/account", api_account, methods=["POST"])] if LOCAL else []),
    *mcp_starlette.routes,
]

app = Starlette(routes=routes, lifespan=lifespan)
if LOCAL:
    app.add_middleware(LocalOnly)
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    if LOCAL and not os.environ.get("HOST"):
        logging.warning("No long MCP_SECRET set: listening on this computer only.")
    uvicorn.run(app, host=HOST, port=port, proxy_headers=not LOCAL, forwarded_allow_ips="*")
