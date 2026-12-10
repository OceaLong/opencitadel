"""``evidence_anchors`` recorder (0067): one row per anchoring attempt of an export.

Exports run under auditor or admin principals, and auditors may not write the
table (RLS), so every write uses its own system authorization, like the
signing key store. ``package_digest`` is ``sha256(manifest.json)``: the value
the receipt covers.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.models.authorization import AuthorizationContext
from app.infrastructure.security.db_authorization import configure_session_authorization


class DBEvidenceAnchorRecorder:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._authorization = AuthorizationContext.system("evidence-anchor")

    async def record(
        self, *, package_digest: str, kind: str, status: str, receipt: bytes | None
    ) -> None:
        async with self._session_factory() as session:
            await configure_session_authorization(session, self._authorization)
            await session.execute(
                text(
                    "INSERT INTO evidence_anchors (id, package_digest, kind, status, receipt) "
                    "VALUES (:id, :digest, :kind, :status, :receipt)"
                ),
                {
                    "id": uuid.uuid4(),
                    "digest": package_digest,
                    "kind": kind,
                    "status": status,
                    "receipt": receipt,
                },
            )
            await session.commit()
