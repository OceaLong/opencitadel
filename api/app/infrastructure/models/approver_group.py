"""Team approver groups and their members (Phase 4, migration 0054)."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, PrimaryKeyConstraint, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ApproverGroupORM(Base):
    __tablename__ = "approver_groups"
    __table_args__ = (UniqueConstraint("team_id", "name", name="uq_approver_groups_team_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    team_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class ApproverGroupMemberORM(Base):
    __tablename__ = "approver_group_members"
    __table_args__ = (
        PrimaryKeyConstraint("group_id", "user_id", name="pk_approver_group_members"),
    )

    group_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("approver_groups.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        String(255), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    added_by: Mapped[str] = mapped_column(String(255), nullable=False)
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


__all__ = ["ApproverGroupMemberORM", "ApproverGroupORM"]
