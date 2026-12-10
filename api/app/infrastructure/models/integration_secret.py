"""Integration credentials encrypted under the deployment KEK (migration 0059)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, LargeBinary, String, Text, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class IntegrationSecretORM(Base):
    __tablename__ = "integration_secrets"
    __table_args__ = (
        CheckConstraint(
            "kind <> '' AND label <> '' AND kek_id <> ''",
            name="ck_integration_secrets_identity",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    # Both NULL: the secret of a global integration (system/admin scope only).
    owner_user_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    team_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    kek_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"IntegrationSecretORM(id={self.id}, kind={self.kind!r}, kek_id={self.kek_id!r})"


class IntegrationSecretKekORM(Base):
    """Key check value per kek id: which key an id stands for (key not derivable)."""

    __tablename__ = "integration_secret_keks"

    kek_id: Mapped[str] = mapped_column(Text, primary_key=True)
    check_value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


__all__ = ["IntegrationSecretKekORM", "IntegrationSecretORM"]
