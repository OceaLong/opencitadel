"""Send-time skill authorization exempts the kernel tools (final review I2)."""

from types import SimpleNamespace

import pytest

from app.domain.models.scope import OwnerScope
from app.infrastructure.repositories.db_execution_usage_repository import (
    DBExecutionUsageRepository,
)


class _Session:
    def __init__(self, row):
        self.row = row

    async def execute(self, *_args, **_kwargs):
        row = self.row
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))


ROW = {
    "enabled": True,
    "allowed_tools": ["read_file"],
    "mcp_server_refs": [],
    "a2a_server_refs": [],
}
SCOPE = OwnerScope.personal("user-1")


async def _authorize(name, pack, row=ROW):
    repository = DBExecutionUsageRepository(_Session(row))
    await repository.authorize_tool(
        SCOPE, skill_id="skill-1", name=name, pack=pack, connector_ids=()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "pack"),
    [
        ("plan_write", "plan"),
        ("plan_update", "plan"),
        ("context_read_source", "context"),
        ("tool_search", "tool_search"),
        ("skill_load", "skill_load"),
    ],
)
async def test_kernel_tools_pass_a_restricted_skill_allowlist(name, pack):
    await _authorize(name, pack)


@pytest.mark.asyncio
async def test_other_tools_and_impostors_stay_bound_by_the_allowlist():
    await _authorize("read_file", "platform")
    with pytest.raises(PermissionError, match="tool_skill_authorization_changed"):
        await _authorize("shell_execute", "platform")
    # A same-named tool of another pack is not the kernel tool.
    with pytest.raises(PermissionError, match="tool_skill_authorization_changed"):
        await _authorize("plan_write", "mcp")
    # A disabled skill still refuses everything, kernel tools included.
    with pytest.raises(PermissionError, match="tool_skill_authorization_changed"):
        await _authorize("plan_write", "plan", row={**ROW, "enabled": False})
