"""In-process fake streamable-HTTP MCP server (httpx MockTransport).

The real MCP SDK client talks JSON-RPC to it through the same
``httpx_client_factory`` seam production uses, so tests observe exactly the
HTTP requests (URL and headers) a remote MCP server would receive.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.infrastructure.external.tools import mcp_client as mcp_client_module


class FakeMCPServer:
    def __init__(self, *, tools: tuple[str, ...] = ("read",), reply: Any = None) -> None:
        self.tools = tools
        self.reply = reply if reply is not None else {"ok": True}
        self.requests: list[httpx.Request] = []
        self.calls: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result: dict = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": f"fake {name}",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"key": {"type": "string"}},
                        },
                    }
                    for name in self.tools
                ]
            }
        elif method == "tools/call":
            self.calls.append(message["params"])
            result = {
                "content": [{"type": "text", "text": json.dumps(self.reply)}],
                "structuredContent": self.reply,
                "isError": False,
            }
        else:
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601}},
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def install(self, monkeypatch) -> None:
        """Route the MCP client's HTTP factory to this server."""

        def factory(headers=None, timeout=None, auth=None, *, outbound_policy=None):
            return httpx.AsyncClient(
                headers=headers,
                timeout=timeout,
                auth=auth,
                transport=httpx.MockTransport(self.handle),
            )

        monkeypatch.setattr(mcp_client_module, "create_ssrf_safe_mcp_client", factory)


__all__ = ["FakeMCPServer"]
