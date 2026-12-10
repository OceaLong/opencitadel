"""Build immutable runtime Integration contracts from persisted records."""

from app.domain.models.inference import ResourceVisibility
from app.domain.models.integration_runtime import (
    A2ARuntime,
    A2AServerRuntime,
    MCPRuntime,
    MCPServerRuntime,
)
from app.domain.models.integration_server import A2AServerRecord, MCPServerRecord
from app.domain.models.scope import OwnerScope


def integration_credential_scope(record: MCPServerRecord) -> OwnerScope | None:
    """Owner scope the record's secrets belong to (``None``: global integration)."""
    if record.visibility == ResourceVisibility.GLOBAL or record.owner_user_id is None:
        return None
    if record.team_id is not None:
        return OwnerScope.team(record.owner_user_id, record.team_id)
    return OwnerScope.personal(record.owner_user_id)


def mcp_records_to_runtime(records: list[MCPServerRecord]) -> MCPRuntime:
    return MCPRuntime(
        servers={
            record.id: MCPServerRuntime(
                id=record.id,
                name=record.name,
                transport=record.transport,
                enabled=record.enabled,
                description=record.description,
                env=record.env,
                command=record.command,
                args=tuple(record.args) if record.args is not None else None,
                url=record.url,
                headers=record.headers,
                transport_options=record.transport_options,
                tool_policies=record.tool_policies,
                credential_scope=integration_credential_scope(record),
            )
            for record in records
        }
    )


def a2a_records_to_runtime(records: list[A2AServerRecord]) -> A2ARuntime:
    return A2ARuntime(
        servers=tuple(
            A2AServerRuntime(
                id=record.id,
                base_url=record.base_url,
                enabled=record.enabled,
                tool_policies=record.tool_policies,
            )
            for record in records
        )
    )


__all__ = ["a2a_records_to_runtime", "integration_credential_scope", "mcp_records_to_runtime"]
