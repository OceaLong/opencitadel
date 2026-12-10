"""P4-04 approval card: the projector writes the frozen preview fields (0060).

``preview_status``/``preview_summary`` come from the request (single approval
or batch subject); a credential that still reaches the summary is redacted.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.domain.execution.events import StoredEvent
from app.domain.execution.run import RunState
from app.infrastructure.execution.postgres_formal_projector import PostgresFormalProjector

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class _Session:
    def __init__(self) -> None:
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)


def _event() -> StoredEvent:
    return StoredEvent(
        position=5,
        event_id=uuid4(),
        stream_type="run",
        stream_id=str(uuid4()),
        stream_version=5,
        event_type="ApprovalRequested",
        event_schema_version=3,
        public_payload={},
        internal_payload={},
        secret_ref=None,
        owner_user_id="user-1",
        team_id=None,
        correlation_id=uuid4(),
        causation_id=None,
        occurred_at=datetime(2026, 12, 2, tzinfo=UTC),
        prev_hash="0" * 64,
        event_hash="1" * 64,
    )


async def _values(subject: dict) -> dict:
    session = _Session()
    await PostgresFormalProjector._upsert_pending_approval(
        session,
        _event(),
        RunState(run_id=uuid4(), source_entity_type="session", source_entity_id="s"),
        {
            "approval_id": str(uuid4()),
            "approval_kind": "tool_effect",
            "subject_activity_id": str(uuid4()),
            "subject_label": "write_file",
            "risk_summary": "workspace_write: write_file",
            **subject,
        },
        batch_id=None,
        invocation_id=None,
        lineage={},
    )
    (statement,) = session.statements
    return statement.compile(dialect=postgresql.dialect()).params


@pytest.mark.asyncio
async def test_ready_preview_is_projected_with_its_summary_redacted():
    values = await _values(
        {
            "preview_status": "ready",
            "preview_summary": f"write_file /a.py: +1 -1 lines\n+key {SECRET}\n",
        }
    )
    assert values["preview_status"] == "ready"
    assert values["preview_summary"].startswith("write_file /a.py: +1 -1 lines")
    assert SECRET not in values["preview_summary"]


@pytest.mark.asyncio
async def test_unavailable_and_legacy_rows():
    unavailable = await _values({"preview_status": "preview_unavailable"})
    assert (unavailable["preview_status"], unavailable["preview_summary"]) == (
        "preview_unavailable",
        None,
    )
    legacy = await _values({})
    assert (legacy["preview_status"], legacy["preview_summary"]) == (None, None)
    bogus = await _values({"preview_status": "maybe"})
    assert bogus["preview_status"] is None


@pytest.mark.asyncio
async def test_changed_preview_re_approval_is_projected_as_changed():
    """Decision ⑪: the re-approval row keeps ``changed`` and its summary."""
    values = await _values(
        {
            "preview_status": "changed",
            "preview_summary": "write_file /a.py: +2 -1 lines",
            "supersedes_approval_id": str(uuid4()),
        }
    )
    assert values["preview_status"] == "changed"
    assert values["preview_summary"] == "write_file /a.py: +2 -1 lines"
