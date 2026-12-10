"""沙箱 :8080 上 `/vnc` 反代的鉴权与字节桥接测试。

x11vnc 只监听 127.0.0.1:5900，容器外唯一入口是受 Bearer token 保护的 WebSocket `/vnc`。
无/错 token 必须在**任何上游连接发生之前**以 1008 关闭；有效 token 下字节双向透传，
并保留 noVNC 的 `binary`/`base64` 子协议协商。
"""

import asyncio

import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from app.interfaces.endpoints import proxy as proxy_module


@pytest.fixture
async def fake_rfb_server(monkeypatch):
    """模拟本地 x11vnc：连上即发 RFB 版本串，之后把收到的字节大写回显。"""
    connections: list[bool] = []

    async def handle(reader, writer):
        connections.append(True)
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        while data := await reader.read(1024):
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(proxy_module, "VNC_UPSTREAM", ("127.0.0.1", port))
    yield connections
    server.close()
    await server.wait_closed()


async def _expect_policy_violation(url: str, **kwargs) -> None:
    async with websockets.connect(url, proxy=None, **kwargs) as ws:
        with pytest.raises(ConnectionClosed) as exc_info:
            await ws.recv()
    assert exc_info.value.rcvd is not None
    assert exc_info.value.rcvd.code == 1008


async def test_vnc_rejects_missing_token_before_upstream_connect(proxy_server, fake_rfb_server):
    await _expect_policy_violation(f"ws://{proxy_server.host}/vnc")
    assert fake_rfb_server == []


async def test_vnc_rejects_wrong_token(proxy_server, fake_rfb_server):
    await _expect_policy_violation(
        f"ws://{proxy_server.host}/vnc",
        additional_headers={"Authorization": "Bearer not-the-token"},
    )
    assert fake_rfb_server == []


async def test_vnc_fails_closed_when_token_not_configured(
    proxy_server, fake_rfb_server, monkeypatch
):
    monkeypatch.setenv("SANDBOX_ACCESS_TOKEN", "")
    await _expect_policy_violation(
        f"ws://{proxy_server.host}/vnc",
        additional_headers={"Authorization": "Bearer "},
    )
    assert fake_rfb_server == []


async def test_vnc_bridges_bytes_both_ways_with_valid_token(proxy_server, fake_rfb_server):
    async with websockets.connect(
        f"ws://{proxy_server.host}/vnc",
        additional_headers={"Authorization": f"Bearer {proxy_server.token}"},
        subprotocols=["binary"],
        proxy=None,
    ) as ws:
        assert ws.subprotocol == "binary"
        assert await ws.recv() == b"RFB 003.008\n"
        await ws.send(b"hello vnc")
        assert await ws.recv() == b"HELLO VNC"
    assert fake_rfb_server == [True]


async def test_vnc_accepts_connection_without_subprotocol(proxy_server, fake_rfb_server):
    """api 侧 websockets.connect 不带子协议，反代必须照常接受并透传。"""
    async with websockets.connect(
        f"ws://{proxy_server.host}/vnc",
        additional_headers={"Authorization": f"Bearer {proxy_server.token}"},
        proxy=None,
    ) as ws:
        assert ws.subprotocol is None
        assert await ws.recv() == b"RFB 003.008\n"
