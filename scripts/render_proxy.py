"""Lightweight reverse proxy for running Sellbird Dashboard on Render.

Sellbird's dashboard enforces a loopback bind (127.0.0.1) and checks that
incoming Host / Origin headers match loopback. On Render, the Web Service must
listen on 0.0.0.0:$PORT behind Render's TLS edge. This proxy listens on
0.0.0.0:$PORT, validates same-origin requests against the incoming Host header,
and forwards traffic to the local dashboard on 127.0.0.1:5555 while keeping
Sellbird's Bearer token authentication intact.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from urllib.parse import urlparse

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

logger = logging.getLogger("sellbird.render_proxy")

TARGET_HOST = "127.0.0.1"
TARGET_PORT = int(os.environ.get("DASHBOARD_INTERNAL_PORT", "5555"))
TARGET_BASE = f"http://{TARGET_HOST}:{TARGET_PORT}"
TARGET_AUTHORITY = f"{TARGET_HOST}:{TARGET_PORT}"
SELF_PING_INTERVAL_SECONDS = int(os.environ.get("SELF_PING_INTERVAL_SECONDS", "240"))

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

# Disable keep-alive pooling to loopback uvicorn so Render proxy never hits
# stale half-closed sockets (httpx.ReadError) after uvicorn's 5s keepalive timeout.
_client = httpx.AsyncClient(
    base_url=TARGET_BASE,
    timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
    limits=httpx.Limits(max_keepalive_connections=0, max_connections=100),
    follow_redirects=False,
)


def _same_external_origin(origin: str, incoming_host: str) -> bool:
    """True if Origin matches the external Render host (preserves CSRF checks)."""
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    allowed_hosts = {incoming_host.lower()}
    render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip().lower()
    if render_host:
        allowed_hosts.add(render_host)
    return parsed.netloc.lower() in allowed_hosts


async def _proxy(request: Request) -> Response:
    incoming_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(",", 1)[0].strip()

    forward_headers: list[tuple[str, str]] = []
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in _HOP_BY_HOP or kl in ("host", "content-length"):
            continue
        if kl == "origin" and incoming_host and _same_external_origin(v, incoming_host):
            forward_headers.append(("origin", f"http://{TARGET_AUTHORITY}"))
            continue
        forward_headers.append((k, v))

    forward_headers.append(("host", TARGET_AUTHORITY))
    forward_headers.append(("connection", "close"))

    url = request.url.path
    if request.url.query:
        url = f"{url}?{request.url.query}"

    body = await request.body()
    try:
        upstream = await _client.request(
            method=request.method,
            url=url,
            headers=forward_headers,
            content=body if body else None,
        )
    except httpx.RequestError as exc:
        logger.warning("Upstream request error for %s %s: %s", request.method, url, exc)
        return JSONResponse(
            {"error": "upstream_unavailable", "message": "Dashboard backend temporarily unavailable."},
            status_code=502,
        )

    resp_headers = {
        k: v for k, v in upstream.headers.items()
        if k.lower() not in _HOP_BY_HOP and k.lower() != "content-length"
    }
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=resp_headers,
    )


def _resolve_self_ping_url() -> str:
    """Resolve the public Render URL to ping every 4 minutes."""
    if os.environ.get("SELF_PING_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        return ""
    explicit = os.environ.get("SELF_PING_URL", "").strip()
    if explicit:
        return explicit
    external_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if external_url:
        return external_url.rstrip("/") + "/"
    hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if hostname:
        return f"https://{hostname}/"
    return ""


async def _self_ping_loop(url: str, interval_seconds: int = SELF_PING_INTERVAL_SECONDS) -> None:
    """Ping the public Render URL periodically to help avoid 15-minute idle sleep."""
    logger.info("Self-ping enabled every %ss -> %s", interval_seconds, url)
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as ping_client:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                resp = await ping_client.get(url)
                logger.info("Self-ping %s -> HTTP %s", url, resp.status_code)
            except Exception as exc:
                logger.warning("Self-ping failed for %s: %s", url, exc)


@asynccontextmanager
async def _lifespan(_app):
    ping_task: asyncio.Task | None = None
    ping_url = _resolve_self_ping_url()
    if ping_url and SELF_PING_INTERVAL_SECONDS > 0:
        ping_task = asyncio.create_task(_self_ping_loop(ping_url, SELF_PING_INTERVAL_SECONDS))
    try:
        yield
    finally:
        if ping_task is not None:
            ping_task.cancel()
            try:
                await ping_task
            except asyncio.CancelledError:
                pass
        await _client.aclose()


app = Starlette(
    routes=[Route("/{path:path}", _proxy, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])],
    lifespan=_lifespan,
)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[render_proxy] %(message)s")
    listen_host = os.environ.get("RENDER_PROXY_HOST", "0.0.0.0")
    listen_port = int(os.environ.get("PORT", "10000"))
    uvicorn.run(
        app,
        host=listen_host,
        port=listen_port,
        log_level="warning",
        proxy_headers=True,
        server_header=False,
        date_header=False,
    )
