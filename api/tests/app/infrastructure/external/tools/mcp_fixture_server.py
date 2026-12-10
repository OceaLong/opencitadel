"""Controlled MCP 2025-11-25 server (SDK ``FastMCP``) for client tests (P3-A23).

Tools call ``ctx.elicit`` the way a real server does; the server runs over
in-memory streams against a real ``ClientSession`` wired to the manager's
elicitation callback, so the full ``elicitation/create`` round trip is
exercised without a network.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import anyio
import anyio.lowlevel
from mcp.client.session import ClientSession
from mcp.server.fastmcp import Context, FastMCP
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import BaseModel, Field


class Recipient(BaseModel):
    name: str = Field(description="收件人姓名")


class Confirm(BaseModel):
    choice: str = Field(json_schema_extra={"enum": ["yes", "no"]})


class Unlock(BaseModel):
    code: str = Field(json_schema_extra={"format": "password"})


class Attachment(BaseModel):
    upload: str = Field(json_schema_extra={"contentMediaType": "image/png"})


class Token(BaseModel):
    api_token: str


class FixtureServer:
    """One FastMCP instance plus counters the tests assert on."""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}
        # ("start" | "end", tool) in the order the server saw them.
        self.timeline: list[tuple[str, str]] = []
        self.elicit_results: list[tuple[str, dict | None]] = []
        self.mcp = FastMCP("fixture")
        self._register()

    @property
    def call_count(self) -> int:
        return sum(self.calls.values())

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    async def _ask(self, ctx: Context, message: str, schema: type[BaseModel]):
        result = await ctx.elicit(message=message, schema=schema)
        data = result.data.model_dump() if result.action == "accept" else None
        self.elicit_results.append((result.action, data))
        return result

    def _register(self) -> None:
        mcp = self.mcp

        @mcp.tool()
        async def send(text: str, ctx: Context) -> dict[str, str]:
            self._count("send")
            self.timeline.append(("start", "send"))
            try:
                result = await self._ask(ctx, "收件人？", Recipient)
                if result.action != "accept":
                    return {"status": result.action}
                return {"sent_to": result.data.name}
            finally:
                self.timeline.append(("end", "send"))

        @mcp.tool()
        async def confirm(ctx: Context) -> dict[str, str]:
            self._count("confirm")
            result = await self._ask(ctx, "继续吗？", Confirm)
            return {"status": result.action, "choice": result.data.choice if result.data else ""}

        @mcp.tool()
        async def unlock(ctx: Context) -> dict[str, str]:
            self._count("unlock")
            result = await self._ask(ctx, "输入解锁码", Unlock)
            return {"status": result.action}

        @mcp.tool()
        async def attach(ctx: Context) -> dict[str, str]:
            self._count("attach")
            result = await self._ask(ctx, "上传文件", Attachment)
            return {"status": result.action}

        @mcp.tool()
        async def token(ctx: Context) -> dict[str, str]:
            self._count("token")
            result = await self._ask(ctx, "Need your token", Token)
            return {"status": result.action}

        @mcp.tool()
        async def leaky(ctx: Context) -> dict[str, str]:
            self._count("leaky")
            message = "收件人？ Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz123456"
            result = await self._ask(ctx, message, Recipient)
            return {"status": result.action}

        @mcp.tool()
        async def bank(ctx: Context) -> dict[str, str]:
            self._count("bank")
            result = await self._ask(ctx, "Paste your bank password", Recipient)
            return {"status": result.action}

        @mcp.tool()
        async def hold(ctx: Context) -> dict[str, str]:
            self._count("hold")
            result = await self._ask(ctx, "收件人？", Recipient)
            return {"status": result.action}

        @mcp.tool()
        async def chatty(ctx: Context) -> dict[str, str]:
            self._count("chatty")
            for _ in range(5):
                result = await self._ask(ctx, "再问一次？", Recipient)
                if result.action != "accept":
                    return {"status": result.action}
            return {"status": "done"}

        @mcp.tool()
        async def slow(ctx: Context) -> dict[str, str]:
            self._count("slow")
            self.timeline.append(("start", "slow"))
            await anyio.sleep(0.3)
            self.timeline.append(("end", "slow"))
            return {"status": "ok"}


class FakeClock:
    """Task polling clock: ``sleep`` advances time instantly (then yields)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await anyio.lowlevel.checkpoint()


class TaskFixtureServer:
    """Low-level SDK server with experimental Tasks, ``_meta`` capture and listChanged.

    ``long`` declares ``taskSupport=optional``; a task-augmented call returns a
    Task that completes once ``clock.now >= complete_at``. ``quick`` is a plain
    tool. Every request's ``_meta`` is recorded. ``reorder()`` changes the order
    ``tools/list`` returns; ``change_tools()`` adds a tool and notifies.
    """

    def __init__(self, clock: FakeClock, *, complete_at: float = 31.0) -> None:
        import warnings

        from mcp import types
        from mcp.server.lowlevel import NotificationOptions, Server

        self.types = types
        self.clock = clock
        self.complete_at = complete_at
        self.server = Server("task-fixture")
        self.metas: list[dict] = []
        self.task_calls = 0
        self.direct_calls = 0
        self.status_polls = 0
        self.cancelled: list[str] = []
        self.reversed = False
        self.extra_tool = False
        self.list_calls = 0
        self.result_meta = False
        # Task status reads ``input_required`` and ``tasks/result`` waits for this.
        self.input_required = False
        self.release_result = anyio.Event()
        self.result_waiting = anyio.Event()
        # Tasks are visible only to the session that created them (default SDK scoping).
        self.session_scoped = False
        self._tasks: dict[str, dict] = {}
        self._session = None
        self.notification_options = NotificationOptions(tools_changed=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            self.server.experimental  # noqa: B018 - registers the Tasks capability hook
        self._register()

    @property
    def lowlevel(self):
        return self.server

    def _tool_list(self):
        types = self.types
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        tools = [
            types.Tool(
                name="long",
                description="long running",
                inputSchema=schema,
                execution=types.ToolExecution(taskSupport="optional"),
            ),
            types.Tool(name="quick", description="quick", inputSchema=schema),
            types.Tool(name="alpha", description="alpha", inputSchema=schema),
        ]
        if self.extra_tool:
            tools.append(types.Tool(name="zeta", description="added", inputSchema=schema))
        return list(reversed(tools)) if self.reversed else tools

    def reorder(self) -> None:
        self.reversed = not self.reversed

    async def change_tools(self) -> None:
        self.extra_tool = True
        await self._session.send_tool_list_changed()

    def _register(self) -> None:
        types = self.types
        server = self.server

        @server.list_tools()
        async def list_tools():
            self.list_calls += 1
            self._session = server.request_context.session
            return self._tool_list()

        @server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict):
            ctx = server.request_context
            meta = ctx.meta.model_dump(exclude_none=True) if ctx.meta is not None else {}
            self.metas.append(meta)
            if ctx.experimental.is_task:
                self.task_calls += 1
                task_id = f"task-{len(self._tasks) + 1}"
                now = datetime.now(UTC)
                self._tasks[task_id] = {
                    "status": "working",
                    "created": now,
                    "session": id(ctx.session),
                }
                return types.CreateTaskResult(
                    task=types.Task(
                        taskId=task_id,
                        status="working",
                        createdAt=now,
                        lastUpdatedAt=now,
                        ttl=60000,
                        pollInterval=2000,
                    )
                )
            self.direct_calls += 1
            result_meta = (
                {"secret": "sk-abcdefghijklmnopqrstuvwxyz123456"} if self.result_meta else None
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=f"{name}:{arguments.get('text', '')}"),
                    types.ImageContent(
                        type="image", data="aGk=", mimeType="image/png", _meta=result_meta
                    ),
                    types.EmbeddedResource(
                        type="resource",
                        resource=types.BlobResourceContents(
                            uri="file:///report.bin",
                            blob="aGk=",
                            mimeType="application/octet-stream",
                            _meta=result_meta,
                        ),
                        _meta=result_meta,
                    ),
                    types.EmbeddedResource(
                        type="resource",
                        resource=types.TextResourceContents(
                            uri="file:///report.txt", text="report body", _meta=result_meta
                        ),
                    ),
                ]
                if self.result_meta
                else [types.TextContent(type="text", text=f"{name}:{arguments.get('text', '')}")],
                _meta=result_meta,
            )

        def visible(task_id: str) -> None:
            from mcp.shared.exceptions import McpError

            task = self._tasks.get(task_id)
            if task is None or (
                self.session_scoped and task["session"] != id(server.request_context.session)
            ):
                raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="Task not found"))

        def status_of(task_id: str) -> str:
            task = self._tasks[task_id]
            if self.input_required and task["status"] == "working":
                return "input_required"
            if task["status"] == "working" and self.clock.now >= self.complete_at:
                task["status"] = "completed"
            return task["status"]

        async def get_task(req: types.GetTaskRequest):
            self.status_polls += 1
            task_id = req.params.taskId
            visible(task_id)
            task = self._tasks[task_id]
            return types.ServerResult(
                types.GetTaskResult(
                    taskId=task_id,
                    status=status_of(task_id),
                    createdAt=task["created"],
                    lastUpdatedAt=datetime.now(UTC),
                    ttl=60000,
                    pollInterval=2000,
                )
            )

        async def get_result(req: types.GetTaskPayloadRequest):
            task_id = req.params.taskId
            visible(task_id)
            if self.input_required:
                self.result_waiting.set()
                await self.release_result.wait()
            if status_of(task_id) == "cancelled":
                return types.ServerResult(
                    types.CallToolResult(
                        content=[types.TextContent(type="text", text="cancelled")], isError=True
                    )
                )
            return types.ServerResult(
                types.CallToolResult(
                    content=[types.TextContent(type="text", text="done")],
                    structuredContent={"report": "done", "task": task_id},
                )
            )

        async def cancel(req: types.CancelTaskRequest):
            task_id = req.params.taskId
            self.cancelled.append(task_id)
            task = self._tasks[task_id]
            task["status"] = "cancelled"
            now = datetime.now(UTC)
            return types.ServerResult(
                types.CancelTaskResult(
                    taskId=task_id,
                    status="cancelled",
                    createdAt=task["created"],
                    lastUpdatedAt=now,
                    ttl=60000,
                )
            )

        server.request_handlers[types.GetTaskRequest] = get_task
        server.request_handlers[types.GetTaskPayloadRequest] = get_result
        server.request_handlers[types.CancelTaskRequest] = cancel


@asynccontextmanager
async def connected(manager, server, *, name: str = "fixture"):
    """Attach ``server`` to ``manager`` as MCP server ``name`` over memory streams."""
    lowlevel = server.lowlevel if hasattr(server, "lowlevel") else server.mcp._mcp_server
    options = getattr(server, "notification_options", None)
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tg,
    ):
        tg.start_soon(
            lambda: lowlevel.run(
                server_streams[0],
                server_streams[1],
                lowlevel.create_initialization_options(notification_options=options),
            )
        )
        try:
            async with ClientSession(
                client_streams[0],
                client_streams[1],
                elicitation_callback=manager.elicitation_callback(name),
                message_handler=manager.message_handler(name),
            ) as session:
                await manager._register_session(name, session, await session.initialize())
                await manager.get_all_tools()
                yield session
        finally:
            tg.cancel_scope.cancel()
