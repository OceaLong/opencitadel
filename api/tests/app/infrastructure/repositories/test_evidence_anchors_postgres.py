"""PostgreSQL proof: anchoring outcomes persist under system scope, even during auditor exports."""

import hashlib

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.security.authorization_context import authorization_scope
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import Principal
from app.domain.models.user import GlobalRole
from app.infrastructure.repositories.db_evidence_anchor_repository import (
    DBEvidenceAnchorRecorder,
)
from app.infrastructure.security.db_authorization import configure_session_authorization
from core.config import load_deployment_settings
from tests.app.execution_test_support import authenticated_session_factory
from tests.app.infrastructure.repositories.test_evidence_signing_keys_postgres import _admin_uri

pytestmark = pytest.mark.usefixtures("postgres_integration")

DIGEST = hashlib.sha256(b"anchor-test-manifest").hexdigest()
AUDITOR = AuthorizationContext.for_principal(
    Principal(user_id="anchor-auditor", global_role=GlobalRole.AUDITOR)
)


async def _clear() -> None:
    engine = create_async_engine(_admin_uri())
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM evidence_anchors WHERE package_digest = :d"), {"d": DIGEST}
            )
    finally:
        await engine.dispose()


@pytest.fixture
async def sessions():
    settings = load_deployment_settings()
    engine = create_async_engine(settings.sqlalchemy_database_uri)
    await _clear()
    try:
        yield authenticated_session_factory(
            engine, signing_secret=settings.database_authorization_signing_secret
        )
    finally:
        await _clear()
        await engine.dispose()


async def _rows(sessions, context):
    async with sessions() as session:
        await configure_session_authorization(session, context)
        return (
            await session.execute(
                text(
                    "SELECT kind, status, receipt FROM evidence_anchors "
                    "WHERE package_digest = :d ORDER BY status"
                ),
                {"d": DIGEST},
            )
        ).all()


async def test_recorder_writes_under_system_scope_during_an_auditor_export(sessions):
    recorder = DBEvidenceAnchorRecorder(sessions)

    with authorization_scope(AUDITOR):
        await recorder.record(
            package_digest=DIGEST, kind="rfc3161", status="anchored", receipt=b"\x30\x03tsr"
        )
        await recorder.record(
            package_digest=DIGEST,
            kind="transparency_log",
            status="anchor_unavailable",
            receipt=None,
        )

    rows = await _rows(sessions, AUDITOR)  # auditors read anchors
    assert [(r.kind, r.status, r.receipt) for r in rows] == [
        ("rfc3161", "anchored", b"\x30\x03tsr"),
        ("transparency_log", "anchor_unavailable", None),
    ]


async def test_auditor_cannot_write_anchors_directly(sessions):
    async with sessions() as session:
        await configure_session_authorization(session, AUDITOR)
        with pytest.raises(DBAPIError, match="row-level security"):
            await session.execute(
                text(
                    "INSERT INTO evidence_anchors (id, package_digest, kind, status) "
                    "VALUES (gen_random_uuid(), :d, 'rfc3161', 'anchored')"
                ),
                {"d": DIGEST},
            )
