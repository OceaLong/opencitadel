# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""Phase 3 acceptance (P3-A07): activity-level retry on real PostgreSQL.

A provider 5xx on the round-two model call is retried as the next attempt of
the same logical Activity: rounds 0/1 are never re-run and the Run keeps its
``retry_generation``. Two independent kernel runtimes drain the queues.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from app.application.execution.decisions.base import activity_identity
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
    Harness,
    RoundTools,
    ScriptedTurns,
    _call,
    _runtime,
    v3_handler_closure,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

TWO_TOOL_ROUNDS = [
    [_call("read-0", "lookup", 0)],
    [_call("read-1", "lookup", 1)],
]
FAILED_ORDINAL = 2  # third provider call: the round-two (final answer) model call


class FlakyTurns(ScriptedTurns):
    """Marks the round-two provider call so the transport can answer 503 once."""

    def __init__(self, base, turns):
        super().__init__(base, turns)
        self.provider_calls = 0
        self.failed = 0

    def message(self, wire):
        reply = super().message(wire)
        if wire["max_completion_tokens"] != 1024:
            self.provider_calls += 1
            if len(self.main) == FAILED_ORDINAL + 1 and not self.failed:
                self.failed = 1
                reply = {"__fail__": True}
        return reply


@pytest.fixture
def provider_503_once(monkeypatch):
    """Turn the marked reply into an HTTP 503 at the mocked transport."""
    real = httpx.MockTransport

    def flaky_transport(handler):
        async def send(request):
            response = await handler(request)
            body = json.loads(response.content) if response.status_code == 200 else {}
            choices = body.get("choices") or [{}]
            if choices[0].get("message", {}).get("__fail__"):
                return httpx.Response(503, json={"error": {"message": "upstream overloaded"}})
            return response

        return real(send)

    monkeypatch.setattr(httpx, "MockTransport", flaky_transport)


def _flaky_runtime():
    return _runtime(
        TWO_TOOL_ROUNDS, response_factory=lambda base: FlakyTurns(base, TWO_TOOL_ROUNDS)
    )


@pytest.mark.usefixtures("provider_503_once")
@pytest.mark.parametrize("compact_runtime", [_flaky_runtime()], indirect=True)
async def test_p3_a07_two_workers_provider_5xx_round_two_zero_rerun(compact_runtime):
    r = compact_runtime
    tools = RoundTools()
    h = await Harness(r, tools).start()

    async def settle_waiting_retry(state):
        # Backoff is 5s: make the durable retry timer due instead of sleeping.
        if state.wait_reason == "activity_retry":
            async with r.uow(r.auth) as work:
                await work.db_session.execute(
                    text(
                        "UPDATE execution_scheduled_commands SET due_at = clock_timestamp() "
                        "WHERE status = 'pending' AND command_envelope->>'stream_id' = :run"
                    ),
                    {"run": str(r.binding.run_id)},
                )
                await work.commit()
            await r.kernel.run_timers_once(limit=10)

    try:
        done = None
        for _ in range(160):
            await h.tick(allow=frozenset({"failed"}))
            done = await h.state()
            if done.status.value in {"completed", "failed", "cancelled"}:
                break
            await settle_waiting_retry(done)
        await r.kernel.run_projector_once(r.scope, limit=200)
        async with r.uow(r.auth) as work:
            rows = (
                await work.db_session.execute(
                    text(
                        "SELECT activity_id, activity_type, request_generation, status "
                        "FROM execution_activity_tasks WHERE aggregate_id = :run"
                    ),
                    {"run": str(r.binding.run_id)},
                )
            ).all()
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    by_id = {row.activity_id: row.status for row in rows}
    identity = SimpleNamespace(run_id=r.binding.run_id, retry_generation=0)

    def attempts(key):
        found = {n: by_id.get(activity_identity(identity, key, attempt=n)) for n in range(3)}
        return [(n, found[n]) for n in sorted(found) if found[n]]

    # Rounds 0 and 1 ran exactly once: one row each, attempt 0.
    for key in (
        "context:prepare:0:0",
        "model:0",
        "tool:0:0:read-0",
        "context:prepare:1:0",
        "model:1",
        "tool:1:0:read-1",
        "context:prepare:2:0",
    ):
        assert attempts(key) == [(0, "succeeded")], (key, attempts(key))
    assert attempts("model:2") == [(0, "failed"), (1, "succeeded")]
    # Nothing else ran: the Run owns exactly these activity rows.
    assert len(rows) == 9
    assert sorted(row.activity_type for row in rows).count("model.call") == 4
    assert {row.request_generation for row in rows} == {0}
    assert done.retry_generation == 0
    turns = r.responses
    assert turns.provider_calls == 4  # three rounds + one retry
    assert sorted(item for _, item in tools.calls) == [0, 1]
