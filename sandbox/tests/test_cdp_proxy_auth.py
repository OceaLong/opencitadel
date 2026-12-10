"""沙箱 :8080 上 `/cdp` 反代的鉴权、URL 改写与 WebSocket 桥接测试。

Chromium 远程调试只监听 127.0.0.1:8222。Playwright `connect_over_cdp("http://<ip>:8080/cdp")`
会先 GET `/cdp/json/version/`，再按返回的 `webSocketDebuggerUrl` 建立 WS——两步都要带
Bearer token，且 JSON 中指向 :8222 的 ws 地址必须改写回受保护的 `/cdp/devtools/...`。
"""

import asyncio
import json
import urllib.error
import urllib.request
from http import HTTPStatus
from types import SimpleNamespace

import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from app.interfaces.endpoints import proxy as proxy_module


@pytest.fixture
async def fake_cdp_server(monkeypatch):
    """模拟 Chromium 的 DevTools 端点：同一端口既答 /json/* HTTP，也接受 /devtools/* WS。"""
    state = SimpleNamespace(http_paths=[], ws_paths=[], port=0)

    def process_request(connection, request):
        if request.path.startswith("/json"):
            state.http_paths.append(request.path)
            body = json.dumps(
                {
                    "Browser": "Chrome/140.0",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{state.port}/devtools/browser/abc",
                }
            )
            response = connection.respond(HTTPStatus.OK, body)
            response.headers["Content-Type"] = "application/json; charset=UTF-8"
            return response
        return None

    async def handler(connection):
        state.ws_paths.append(connection.request.path)
        async for message in connection:
            await connection.send(json.dumps({"echo": json.loads(message)}))

    server = await websockets.serve(handler, "127.0.0.1", 0, process_request=process_request)
    state.port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(proxy_module, "CDP_UPSTREAM", f"127.0.0.1:{state.port}")
    yield state
    server.close()
    await server.wait_closed()


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


async def test_cdp_json_version_requires_token(proxy_server, fake_cdp_server):
    status, _ = await asyncio.to_thread(_http_get, f"http://{proxy_server.host}/cdp/json/version/")
    assert status == 401
    assert fake_cdp_server.http_paths == []


async def test_cdp_json_version_rewrites_ws_url_to_authenticated_proxy(
    proxy_server, fake_cdp_server
):
    status, body = await asyncio.to_thread(
        _http_get,
        f"http://{proxy_server.host}/cdp/json/version/",
        {"Authorization": f"Bearer {proxy_server.token}"},
    )
    assert status == 200
    payload = json.loads(body)
    assert payload["Browser"] == "Chrome/140.0"
    assert payload["webSocketDebuggerUrl"] == f"ws://{proxy_server.host}/cdp/devtools/browser/abc"
    # 路径（含 Playwright 追加的尾斜杠）原样转发到上游
    assert fake_cdp_server.http_paths == ["/json/version/"]


async def test_cdp_devtools_ws_rejects_missing_token_before_upstream_connect(
    proxy_server, fake_cdp_server
):
    async with websockets.connect(
        f"ws://{proxy_server.host}/cdp/devtools/browser/abc", proxy=None
    ) as ws:
        with pytest.raises(ConnectionClosed) as exc_info:
            await ws.recv()
    assert exc_info.value.rcvd is not None
    assert exc_info.value.rcvd.code == 1008
    assert fake_cdp_server.ws_paths == []


async def test_cdp_devtools_ws_bridges_messages_with_valid_token(proxy_server, fake_cdp_server):
    async with websockets.connect(
        f"ws://{proxy_server.host}/cdp/devtools/browser/abc",
        additional_headers={"Authorization": f"Bearer {proxy_server.token}"},
        proxy=None,
    ) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
        reply = json.loads(await ws.recv())
    assert reply == {"echo": {"id": 1, "method": "Browser.getVersion"}}
    assert fake_cdp_server.ws_paths == ["/devtools/browser/abc"]
