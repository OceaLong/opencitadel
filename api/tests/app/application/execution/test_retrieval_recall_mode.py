"""``MemoryPolicy.recall_mode`` governs long-term memory recall in the retrieval activity."""

import pytest

from app.application.execution.activities.retrieval import RetrievalActivityHandler
from app.domain.execution.activity import ActivityContext
from app.domain.runtime_policy import ExecutionPolicy, MemoryExecutionPolicy
from tests.app.application.execution.test_conversation_activities import (
    Catalog,
    Memories,
    Objects,
    request,
)
from tests.app.execution_test_support import run_execution_context_for


class CountingMemories(Memories):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def recall_for_session(self, session_id, *, owner_scope, policy):
        self.calls += 1
        return await super().recall_for_session(session_id, owner_scope=owner_scope, policy=policy)


def _context(mode: str) -> ActivityContext:
    return ActivityContext(
        worker_id="worker-1",
        claim_generation=1,
        idempotency_key="activity-1",
        owner_user_id="user-1",
        team_id=None,
        run=run_execution_context_for(
            "agent", policy=ExecutionPolicy(memory=MemoryExecutionPolicy(recall_mode=mode))
        ),
    )


async def _run(mode: str, input_payload: dict) -> tuple[CountingMemories, list]:
    objects, memories = Objects(), CountingMemories()
    handler = RetrievalActivityHandler(objects=objects, tools=Catalog(), memories=memories)
    outcome = await handler.execute(
        request("retrieval.search", input_payload=input_payload), _context(mode)
    )
    assert outcome.status == "succeeded"
    return memories, objects.written[0][1]["message"]["content"]


@pytest.mark.asyncio
async def test_p3_recall_mode_always_recalls() -> None:
    memories, content = await _run("always", {})
    assert memories.calls == 1
    assert "long_term_memory" in content


@pytest.mark.asyncio
async def test_p3_recall_mode_off_skips_memory_but_keeps_knowledge_sources() -> None:
    memories, content = await _run("off", {"recall": True})
    assert memories.calls == 0
    assert "long_term_memory" not in content
    assert "design" in content


@pytest.mark.asyncio
async def test_p3_recall_mode_on_demand_recalls_only_when_requested() -> None:
    memories, content = await _run("on_demand", {})
    assert memories.calls == 0
    assert "long_term_memory" not in content
    memories, content = await _run("on_demand", {"recall": True})
    assert memories.calls == 1
    assert "long_term_memory" in content
