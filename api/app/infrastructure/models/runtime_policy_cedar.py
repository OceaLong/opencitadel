"""PostgreSQL authority for immutable workspace Cedar policy revisions."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Identity, Integer, String, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.models.base import Base


class CedarPolicyRevisionORM(Base):
    __tablename__ = "runtime_policy_cedar_revisions"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, Identity(), unique=True, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), unique=True, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    schema_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sql_text("CURRENT_TIMESTAMP(0)"),
    )


__all__ = ["CedarPolicyRevisionORM"]
