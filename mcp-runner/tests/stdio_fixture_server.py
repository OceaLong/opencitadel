"""Local stdio MCP server the runner tests start as the runner's child.

Tools: ``echo`` (text, request ``_meta`` and the child's env), ``pid``,
``ask`` (elicits during the call), ``crash`` (the process exits), ``long``
(experimental Tasks: a task-augmented call returns a Task that completes
immediately). Run as ``python stdio_fixture_server.py``.
"""

from __future__ import annotations

import os
import warnings
from datetime import UTC, datetime

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}


def build() -> Server:
    server = Server("runner-fixture")
    tasks: dict[str, dict] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        server.experimental  # noqa: B018 - registers the Tasks capability hook

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(name=name, description=name, inputSchema=SCHEMA)
            for name in ("echo", "pid", "ask", "crash")
        ] + [
            types.Tool(
                name="long",
                description="long",
                inputSchema=SCHEMA,
                execution=types.ToolExecution(taskSupport="optional"),
            )
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict):
        ctx = server.request_context
        if name == "echo":
            meta = ctx.meta.model_dump(exclude_none=True) if ctx.meta is not None else {}
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(arguments.get("text", "")))],
                structuredContent={
                    "text": arguments.get("text", ""),
                    "meta": meta,
                    "env": sorted(os.environ),
                    "service_secret": os.environ.get("SERVICE_SECRET", ""),
                },
            )
        if name == "pid":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(os.getpid()))],
                structuredContent={"pid": os.getpid()},
            )
        if name == "ask":
            answer = await ctx.session.elicit(
                "收件人？",
                {"type": "object", "properties": {"name": {"type": "string"}}},
                related_request_id=ctx.request_id,
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=answer.action)],
                structuredContent={"action": answer.action, "content": answer.content},
            )
        if name == "crash":
            os._exit(3)
        if name == "long" and ctx.experimental.is_task:
            now = datetime.now(UTC)
            task_id = f"task-{len(tasks) + 1}"
            tasks[task_id] = {"created": now, "text": arguments.get("text", "")}
            return types.CreateTaskResult(
                task=types.Task(
                    taskId=task_id,
                    status="working",
                    createdAt=now,
                    lastUpdatedAt=now,
                    ttl=60000,
                    pollInterval=100,
                )
            )
        return types.CallToolResult(content=[types.TextContent(type="text", text=name)])

    async def get_task(req: types.GetTaskRequest):
        task = tasks[req.params.taskId]
        return types.ServerResult(
            types.GetTaskResult(
                taskId=req.params.taskId,
                status="completed",
                createdAt=task["created"],
                lastUpdatedAt=datetime.now(UTC),
                ttl=60000,
                pollInterval=100,
            )
        )

    async def get_result(req: types.GetTaskPayloadRequest):
        task = tasks[req.params.taskId]
        return types.ServerResult(
            types.CallToolResult(
                content=[types.TextContent(type="text", text="done")],
                structuredContent={"task": req.params.taskId, "text": task["text"]},
            )
        )

    server.request_handlers[types.GetTaskRequest] = get_task
    server.request_handlers[types.GetTaskPayloadRequest] = get_result
    return server


async def run() -> None:
    server = build()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(run)
