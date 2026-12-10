"""Named team approver groups: members may decide the team's approvals (Phase 4)."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.domain.utils.time_utils import utc_now


class ApproverGroupMember(BaseModel):
    group_id: str
    user_id: str
    added_by: str
    added_at: datetime = Field(default_factory=utc_now)


class ApproverGroup(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    team_id: str
    name: str = Field(min_length=1, max_length=128)
    created_by: str
    created_at: datetime = Field(default_factory=utc_now)
    members: tuple[ApproverGroupMember, ...] = ()
