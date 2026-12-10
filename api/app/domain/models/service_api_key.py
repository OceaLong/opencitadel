import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, Field

from app.domain.utils.time_utils import utc_now

# Scopes a service key may carry (P4-06). ``kb:read:{id}`` names one knowledge
# base; every other scope is one of these literals.
SERVICE_KEY_SCOPES = ("a2a:invoke", "runs:read", "approvals:decide")
KB_READ_SCOPE_PREFIX = "kb:read:"
# Scopes that change state; an auditor may never hold them.
WRITE_SCOPES = frozenset({"a2a:invoke", "approvals:decide"})

_KB_READ_SCOPE = re.compile(r"^kb:read:[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def is_known_scope(scope: str) -> bool:
    return scope in SERVICE_KEY_SCOPES or bool(_KB_READ_SCOPE.fullmatch(scope))


def service_key_approver_id(key_id: str) -> str:
    """The approver identity a service key decides as (never a user id)."""
    return f"service_key:{key_id}"


@dataclass(frozen=True, slots=True)
class ServiceKeyApprover:
    """A service key deciding an approval (decision ⑦: T0/T1 only).

    It decides as ``service_key_approver_id(key_id)`` with its owner's standing:
    ``owner_user_id`` created it, ``team_id`` is its bound team (None = the
    owner's personal workspace only).
    """

    key_id: str
    owner_user_id: str
    team_id: str | None

    @property
    def approver_id(self) -> str:
        return service_key_approver_id(self.key_id)


class ServiceApiKey(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    owner_user_id: str
    name: str
    key_hash: str
    prefix: str
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    # None means the key never expires (backward compatible with keys minted
    # before expiry support existed).
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    # Declared scopes (sorted, unique). Fixed at creation.
    scopes: tuple[str, ...] = ()
    # Bound team: the key acts only in this team workspace; None = the
    # owner's personal workspace only.
    team_id: str | None = None
    # Minted before scopes existed: keeps its full pre-upgrade behaviour and
    # is flagged so the owner narrows it (replace it with a scoped key).
    legacy_full: bool = False

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def is_expired(self, *, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now

    def allows(self, scope: str) -> bool:
        return self.legacy_full or scope in self.scopes

    def declares(self, scope: str) -> bool:
        """Explicitly declared: ``legacy_full`` does not count (approval power, decision ⑦)."""
        return scope in self.scopes
