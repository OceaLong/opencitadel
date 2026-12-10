"""FastMCP registration for the fixed write and recovery operations.

Structure mirrors ops-collector/src/opencitadel_ops_collector/server.py.
Unlike the Collector (every tool annotated READ_ONLY), the three write
tools here are annotated readOnlyHint=False, destructiveHint=True so
callers cannot mistake restart/scale/rollback for safe, repeatable reads.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .actuator import Actuator
from .capabilities import capability_manifest
from .config import ActuatorSettings
from .http_auth import BearerTokenMiddleware, require_http_token

READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False
)


def create_server(settings: ActuatorSettings | None = None) -> FastMCP:
    cfg = settings or ActuatorSettings()
    actuator = Actuator(cfg)
    server = FastMCP(
        "OpenCitadel Ops Actuator",
        instructions=(
            "Fixed, bounded, registered write actions for Kubernetes workloads. "
            "Every write tool requires an idempotency_key and is never retried "
            "automatically on failure; retry decisions belong to the caller's "
            "approval chain."
        ),
        host=cfg.host,
        port=cfg.port,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )

    @server.tool(name="get_capabilities", annotations=READ_ONLY)
    async def get_capabilities() -> dict:
        """Return deterministic tool and schema hashes without mutating any target."""
        return capability_manifest(cfg.target_ref)

    @server.tool(name="get_operation", annotations=READ_ONLY)
    async def get_operation(operation_id: str) -> dict:
        """Read the original operation receipt; never invoke a workload write."""
        return await actuator.get_operation(operation_id)

    @server.tool(name="get_target", annotations=READ_ONLY)
    async def get_target(
        namespace: str, workload: str, kind: Literal["deployment", "statefulset"]
    ) -> dict:
        """Read a registered workload's current UID for a new approval; never patch it."""
        return await actuator.get_target(namespace, workload, kind)

    @server.tool(name="plan_operation", annotations=READ_ONLY)
    async def plan_operation(
        action: Literal["restart_workload", "scale_workload", "rollback_workload"],
        namespace: str,
        workload: str,
        kind: Literal["deployment", "statefulset"],
        parameters: dict[str, Any] | None = None,
    ) -> dict:
        """Plan a registered action: target, before snapshot, planned patch and digest; never patch."""
        return await actuator.plan_operation(
            namespace=namespace, workload=workload, kind=kind, action=action, parameters=parameters
        )

    @server.tool(name="restart_workload", annotations=WRITE)
    async def restart_workload(
        namespace: str,
        workload: str,
        kind: Literal["deployment", "statefulset"],
        idempotency_key: str,
        operation_id: str,
        payload_digest: str,
        target_uid: str,
    ) -> dict:
        """Roll a registered Deployment or StatefulSet by patching its pod template restart annotation."""
        return await actuator.restart_workload(
            namespace, workload, kind, idempotency_key, operation_id, payload_digest, target_uid
        )

    @server.tool(name="scale_workload", annotations=WRITE)
    async def scale_workload(
        namespace: str,
        workload: str,
        kind: Literal["deployment", "statefulset"],
        replicas: int,
        idempotency_key: str,
        operation_id: str,
        payload_digest: str,
        target_uid: str,
    ) -> dict:
        """Scale a registered Deployment or StatefulSet to a replica count within its registered bounds."""
        return await actuator.scale_workload(
            namespace,
            workload,
            kind,
            replicas,
            idempotency_key,
            operation_id,
            payload_digest,
            target_uid,
        )

    @server.tool(name="rollback_workload", annotations=WRITE)
    async def rollback_workload(
        namespace: str,
        workload: str,
        kind: Literal["deployment", "statefulset"],
        idempotency_key: str,
        operation_id: str,
        payload_digest: str,
        target_uid: str,
    ) -> dict:
        """Roll a registered Deployment back to its previous ReplicaSet template. StatefulSets are not supported."""
        return await actuator.rollback_workload(
            namespace, workload, kind, idempotency_key, operation_id, payload_digest, target_uid
        )

    return server


def build_http_app(settings: ActuatorSettings | None = None):
    """Return the streamable-http ASGI app wrapped in mandatory bearer auth.

    The token is validated eagerly so a mis-provisioned process fails to start
    instead of silently exposing unauthenticated write actions.
    """
    cfg = settings or ActuatorSettings()
    token = require_http_token(cfg.token)
    app = create_server(cfg).streamable_http_app()
    app.add_middleware(BearerTokenMiddleware, token=token)
    return app


def run_server(settings: ActuatorSettings, transport: str) -> None:
    """Run the Actuator over the selected transport, enforcing auth on HTTP."""
    if transport == "stdio":
        create_server(settings).run(transport="stdio")
        return

    import uvicorn

    app = build_http_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, access_log=False)
