"""Remote Streamable HTTP wrapper for moodle-student-mcp + WhatsApp live watcher.

Exposes:
  - GET  /health                    -> health check
  - ALL  /{MCP_SECRET}/mcp          -> MCP Streamable HTTP endpoint (Claude, n8n, etc.)
  - POST /{MCP_SECRET}/tool/{name}  -> simple JSON tool runner
  - POST /{MCP_SECRET}/watch/check  -> trigger an immediate Moodle check
  - POST /{MCP_SECRET}/watch/test   -> send a test WhatsApp message via CallMeBot
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# Default timezone before moodle_mcp loads settings
os.environ.setdefault("MOODLE_TIMEZONE", "Asia/Gaza")

from moodle_mcp.server import mcp  # noqa: E402
import watcher  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

MCP_SECRET = os.environ.get("MCP_SECRET", "").strip().strip("/")
PREFIX = f"/{MCP_SECRET}" if MCP_SECRET else ""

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
            "configured": bool(os.environ.get("MOODLE_URL") and os.environ.get("MOODLE_TOKEN")),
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
    """Send a test alert to all configured channels (ntfy and/or WhatsApp)."""
    res = await watcher.send_all(
        "الاتصال يعمل بنجاح — ستصلك التنبيهات هنا تلقائياً عند أي جديد في مساقاتك.",
        title="مراقب المودل — اختبار",
        priority=3,
    )
    ok = bool(res) and all(v.get("ok") for v in res.values())
    return JSONResponse({"ok": ok, "delivery": res}, status_code=200 if ok else 400)


@asynccontextmanager
async def lifespan(starlette_app: Starlette):
    task = asyncio.create_task(watcher.watcher_loop())
    try:
        async with mcp_starlette.router.lifespan_context(mcp_starlette):
            yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


routes = [
    Route("/", health, methods=["GET"]),
    Route("/health", health, methods=["GET"]),
    Route(f"{PREFIX}/tool/{{tool_name}}", call_tool_http, methods=["POST"]),
    Route(f"{PREFIX}/watch/check", watch_check, methods=["POST"]),
    Route(f"{PREFIX}/watch/test", watch_test, methods=["POST"]),
    *mcp_starlette.routes,
]

app = Starlette(routes=routes, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, proxy_headers=True, forwarded_allow_ips="*")
