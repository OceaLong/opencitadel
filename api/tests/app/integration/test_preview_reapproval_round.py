# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""P4 decision ⑪ on real PostgreSQL: a v3 round call whose preview changed.

The gated call is approved in the round's batch, its preview changes before
the send, the send is stopped (``TOOL_PREVIEW_CHANGED``) and superseded, the
call is re-previewed and re-approved alone, and only then sent once. The next
model turn sees that send's result for the call -- not the first send's
failure placeholder -- under the call's stable round handle.
"""

import json

import pytest

from app.domain.execution.context_models import ContextCompilation
from app.domain.execution.preview import PreviewBody
from app.domain.execution.run import preview_reapproval_chain
from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.base import BaseTool, tool
from app.infrastructure.execution.context_round_results import (
    effective_activity,
    round_tool_activities,
)
from tests.app.infrastructure.repositories.test_context_physical_dispatch import (
    budget_binding_fixture,
    compact_runtime,
    configurations,
    datasets,
    fresh_f07_database,
    isolated_database,
    object_sessions,
)
from tests.app.integration.test_phase3_round_batches import (
    GATED_READ,
    Harness,
    _call,
    _decide_batch,
    _prepared_manifests,
    _round_calls,
    _runtime,
    _status,
    _tool_messages,
    v3_handler_closure,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]


class LabelTools(BaseTool):
    """One gated write-like call with a diff preview of the live label."""

    name = "phase4_label"

    def __init__(self) -> None:
        super().__init__()
        self.label = "draft"
        self.calls: list[str] = []
        self.previews = 0

    @tool(
        name="set_label",
        description="Replace the record label after review",
        parameters={"label": {"type": "string"}},
        required=["label"],
        policy=GATED_READ,
        preview_capability="diff",
    )
    async def set_label(self, label):
        self.calls.append(label)
        before, self.label = self.label, label
        return ToolResult(success=True, data={"before": before, "after": label})

    async def preview_set_label(self, label) -> PreviewBody:
        self.previews += 1
        return PreviewBody(
            kind="diff",
            summary=f"-{self.label}\n+{label}",
            body={"before": self.label, "after": label},
        )


TURN = [
    [
        {
            "id": "label-0",
            "type": "function",
            "function": {"name": "set_label", "arguments": json.dumps({"label": "final"})},
        },
        _call("free-0", "lookup", 10),
    ]
]


@pytest.mark.parametrize("compact_runtime", [_runtime(TURN)], indirect=True)
async def test_v3_round_re_approved_call_shows_its_final_send(compact_runtime):
    from tests.app.integration.test_phase3_round_batches import RoundTools

    class Tools:
        def __init__(self):
            self.label, self.round = LabelTools(), RoundTools()

        def packs(self):
            return [self.label, self.round]

    tools = Tools()
    h = await Harness(compact_runtime, tools).start()
    try:
        waiting = await h.drive(
            lambda s: len(s.pending_approvals) == 1 and not s.active_activity_ids
        )
        assert tools.label.previews == 1
        # Someone edits the label after the preview the reviewer approves.
        tools.label.label = "edited elsewhere"
        await _decide_batch(h, waiting, [("approved", "")])
        reapproval = await h.drive(
            lambda s: (
                any(item.superseded_by for item in s.approval_supersessions)
                and len(s.pending_approvals) == 1
            ),
            allow=frozenset({"failed"}),
        )
        assert tools.label.calls == []  # nothing was sent before the re-approval
        (record,) = reapproval.approval_supersessions
        (pending,) = reapproval.pending_approvals
        assert pending.approval_id == record.superseded_by
        service = h.agent_service()
        entry = await service._run_projection.pending_approval(
            approval_id=pending.approval_id, owner_scope=h.r.scope
        )
        assert entry.preview_status == "changed"
        assert "edited elsewhere" in entry.preview_summary
        await service.decide_approval(
            approval_id=pending.approval_id,
            owner_scope=h.r.scope,
            decision="approved",
            principal=h.r.principal,
        )
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert tools.label.calls == ["final"]  # sent exactly once
    declared = _round_calls(done)[0]
    chain = preview_reapproval_chain(done, declared)
    assert len(chain) == 2
    assert _status(done, chain[0]) == "failed"
    assert _status(done, chain[1]) == "succeeded"
    assert effective_activity(done, declared) == chain[1]
    assert set(chain) <= round_tool_activities(done)
    # The next model turn: one result per call, the re-approved send's for label-0.
    final = h.r.responses.main[-1]
    results = _tool_messages(final)
    assert [m["tool_call_id"] for m in results] == ["label-0", "free-0"]
    sent = json.loads(results[0]["content"])
    assert sent["success"] is True
    assert sent["data"] == {"before": "edited elsewhere", "after": "final"}
    manifests = await _prepared_manifests(h.r, done)
    assert manifests
