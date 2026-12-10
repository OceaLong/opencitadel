import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.models.service_api_key import ServiceApiKey

from .base import Base


class ServiceApiKeyORM(Base):
    __tablename__ = "service_api_keys"

    id: Mapped[str] = mapped_column(
        String(255), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    owner_user_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # NULL means the key never expires (backward compatible).
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP(0)")
    )
    # Bound team (NULL: the owner's personal workspace only).
    team_id: Mapped[str | None] = mapped_column(
        String(255), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Minted before scopes existed (0058 marks every pre-existing key).
    legacy_full: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    @classmethod
    def from_domain(cls, key: ServiceApiKey) -> "ServiceApiKeyORM":
        # Scopes live in ``service_api_key_scopes`` (written by the repository).
        return cls(
            id=key.id,
            owner_user_id=key.owner_user_id,
            name=key.name,
            key_hash=key.key_hash,
            prefix=key.prefix,
            last_used_at=key.last_used_at,
            revoked_at=key.revoked_at,
            expires_at=key.expires_at,
            created_at=key.created_at,
            team_id=key.team_id,
            legacy_full=key.legacy_full,
        )

    def update_from_domain(self, key: ServiceApiKey) -> None:
        self.name = key.name
        self.key_hash = key.key_hash
        self.prefix = key.prefix
        self.last_used_at = key.last_used_at
        self.revoked_at = key.revoked_at
        self.expires_at = key.expires_at

    def to_domain(self, scopes: tuple[str, ...] = ()) -> ServiceApiKey:
        return ServiceApiKey(
            id=self.id,
            owner_user_id=self.owner_user_id,
            name=self.name,
            key_hash=self.key_hash,
            prefix=self.prefix,
            last_used_at=self.last_used_at,
            revoked_at=self.revoked_at,
            expires_at=self.expires_at,
            created_at=self.created_at,
            scopes=scopes,
            team_id=self.team_id,
            legacy_full=self.legacy_full,
        )


class ServiceApiKeyScopeORM(Base):
    """One declared scope of a service key (fixed at creation)."""

    __tablename__ = "service_api_key_scopes"

    key_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("service_api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    scope: Mapped[str] = mapped_column(Text, primary_key=True)


class ServiceApiKeyTaskORM(Base):
    """An A2A task (session) a service key started; an ``a2a:invoke``-only key reads only these."""

    __tablename__ = "service_api_key_tasks"

    key_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("service_api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    session_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
