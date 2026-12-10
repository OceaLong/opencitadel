"""沙箱数据面反向代理：在受 token 保护的 :8080 上转发 VNC 与 Chrome DevTools。

x11vnc(127.0.0.1:5900) 与 Chromium 远程调试(127.0.0.1:8222) 只监听回环地址，容器外的
唯一入口是本模块的三条路由：

* WebSocket ``/vnc``                      -> TCP 127.0.0.1:5900（RFB 原始字节）
* HTTP      ``/cdp/json[...]``            -> http://127.0.0.1:8222/json[...]（改写 ws 地址）
* WebSocket ``/cdp/devtools/{target}``    -> ws://127.0.0.1:8222/devtools/{target}

Starlette 的 http 中间件不作用于 WebSocket 路由，因此两条 WS 路由在握手阶段显式校验
Bearer token；未通过时先 accept 再以 1008 关闭，让 api 侧拿到明确的关闭码而不是握手异常。
HTTP 路由由 ``require_sandbox_token_middleware`` 统一保护（``/cdp/`` 前缀）。
"""

import asyncio
import contextlib
import logging
import re
import urllib.error
import urllib.request

import websockets
from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.core.middleware import sandbox_token_matches

logger = logging.getLogger(__name__)

router = APIRouter(tags=["数据面代理"])

# 上游地址以模块常量暴露，便于测试替换成假服务。
VNC_UPSTREAM: tuple[str, int] = ("127.0.0.1", 5900)
CDP_UPSTREAM: str = "127.0.0.1:8222"

_CDP_HTTP_TIMEOUT_SECONDS = 5
_TCP_READ_CHUNK = 64 * 1024

# Chromium /json/* 返回的 ws 地址形如 ws://127.0.0.1:8222/devtools/...；
# devtoolsFrontendUrl 里则是 ws=127.0.0.1:8222/devtools/... 查询参数。
_WS_URL_RE = re.compile(r"ws://[^/\"\s]+/devtools/")
_WS_PARAM_RE = re.compile(r"ws=[^/\"\s&]+/devtools/")


def _select_novnc_subprotocol(websocket: WebSocket) -> str | None:
    """与 api 侧 VNC 端点相同的 noVNC 子协议选择（binary 优先，其次 base64）。"""
    protocols_str = websocket.headers.get("sec-websocket-protocol", "")
    protocols = [p.strip() for p in protocols_str.split(",")]
    if "binary" in protocols:
        return "binary"
    if "base64" in protocols:
        return "base64"
    return None


async def _reject_unauthorized(websocket: WebSocket, subprotocol: str | None = None) -> bool:
    """未携带有效 token 时 accept 后立刻以 1008 关闭；返回 True 表示已拒绝。"""
    if sandbox_token_matches(websocket.headers.get("authorization")):
        return False
    await websocket.accept(subprotocol=subprotocol)
    await websocket.close(code=1008, reason="unauthorized")
    return True


async def _run_bridge(*coros) -> None:
    """并发运行各方向转发，任一方向结束即取消其余方向。"""
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, (WebSocketDisconnect, ConnectionError)):
                logger.warning("数据面桥接方向异常结束: %r", exc)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _close_quietly(websocket: WebSocket, code: int, reason: str = "") -> None:
    # 客户端已先行断开时 Starlette 会抛 RuntimeError，忽略即可
    with contextlib.suppress(OSError, RuntimeError):
        await websocket.close(code=code, reason=reason)


@router.websocket("/vnc")
async def vnc_proxy(websocket: WebSocket) -> None:
    """把 WebSocket 帧与本地 x11vnc 的 RFB TCP 流双向桥接（替代原无鉴权的 websockify）。"""
    subprotocol = _select_novnc_subprotocol(websocket)
    if await _reject_unauthorized(websocket, subprotocol):
        return

    await websocket.accept(subprotocol=subprotocol)
    try:
        reader, writer = await asyncio.open_connection(*VNC_UPSTREAM)
    except OSError as exc:
        logger.error("连接本地 VNC %s:%s 失败: %s", *VNC_UPSTREAM, exc)
        await _close_quietly(websocket, 1011, "vnc upstream unavailable")
        return

    async def ws_to_tcp() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("bytes")
            if data is None:
                text = message.get("text")
                data = text.encode() if text else b""
            if data:
                writer.write(data)
                await writer.drain()

    async def tcp_to_ws() -> None:
        while True:
            data = await reader.read(_TCP_READ_CHUNK)
            if not data:
                break
            await websocket.send_bytes(data)
        await _close_quietly(websocket, 1000)

    try:
        await _run_bridge(ws_to_tcp(), tcp_to_ws())
    finally:
        writer.close()


def _rewrite_devtools_urls(body: str, public_host: str) -> str:
    """把 Chromium 返回的 :8222 ws 地址改写为经本代理的 ws://<public_host>/cdp/devtools/...。"""
    body = _WS_URL_RE.sub(f"ws://{public_host}/cdp/devtools/", body)
    return _WS_PARAM_RE.sub(f"ws={public_host}/cdp/devtools/", body)


def _fetch_cdp_json(url: str) -> tuple[int, str, bytes]:
    """同步 GET 上游 DevTools HTTP 端点。显式禁用代理，避免容器内 HTTP_PROXY 劫持回环请求。"""
    request = urllib.request.Request(url, headers={"Host": CDP_UPSTREAM}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=_CDP_HTTP_TIMEOUT_SECONDS) as response:
            content_type = response.headers.get("Content-Type", "application/json")
            return response.status, content_type, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", "text/plain"), exc.read()


@router.get("/cdp/json{rest:path}", include_in_schema=False)
async def cdp_http_proxy(rest: str, request: Request) -> Response:
    """转发 /json、/json/version/、/json/list 等 DevTools 发现接口（Playwright 首先访问）。"""
    upstream_url = f"http://{CDP_UPSTREAM}/json{rest}"
    if request.url.query:
        upstream_url = f"{upstream_url}?{request.url.query}"

    try:
        status, content_type, body = await asyncio.to_thread(_fetch_cdp_json, upstream_url)
    except (OSError, urllib.error.URLError) as exc:
        logger.error("请求本地 DevTools %s 失败: %s", upstream_url, exc)
        return Response(
            content='{"detail": "cdp upstream unavailable"}',
            status_code=502,
            media_type="application/json",
        )

    public_host = request.headers.get("host") or f"127.0.0.1:{request.url.port or 8080}"
    rewritten = _rewrite_devtools_urls(body.decode("utf-8", errors="replace"), public_host)
    return Response(content=rewritten, status_code=status, media_type=content_type)


@router.websocket("/cdp/devtools/{target:path}")
async def cdp_ws_proxy(websocket: WebSocket, target: str) -> None:
    """把 CDP WebSocket 会话透传到本地 Chromium（文本/二进制帧均原样转发）。"""
    if await _reject_unauthorized(websocket):
        return

    await websocket.accept()
    upstream_url = f"ws://{CDP_UPSTREAM}/devtools/{target}"

    async def client_to_upstream(upstream) -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                await upstream.send(message["bytes"])
            elif message.get("text") is not None:
                await upstream.send(message["text"])

    async def upstream_to_client(upstream) -> None:
        async for data in upstream:
            if isinstance(data, bytes):
                await websocket.send_bytes(data)
            else:
                await websocket.send_text(data)
        await _close_quietly(websocket, 1000)

    try:
        # CDP 响应（如截图）可能很大，上游方向不限制单帧大小；禁用代理原因同 HTTP 转发。
        async with websockets.connect(upstream_url, max_size=None, proxy=None) as upstream:
            await _run_bridge(client_to_upstream(upstream), upstream_to_client(upstream))
    except (OSError, websockets.exceptions.WebSocketException) as exc:
        logger.error("连接本地 DevTools %s 失败: %s", upstream_url, exc)
        await _close_quietly(websocket, 1011, "cdp upstream unavailable")
