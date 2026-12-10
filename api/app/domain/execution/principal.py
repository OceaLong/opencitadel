"""Run principal and the delegated grant its requester issues at admission (P4-05).

Every Run acts as ``agent:{run_id}``: a principal distinct from the user who
started it. At admission the requester issues the Run a scoped, expiring
``DelegatedGrant`` (tools, knowledge-base versions, integrations, budget). A
grant is never wider than its requester's own authority: it is derived from
what the requester can reach at admission, and a delegated child Run's grant is
the intersection with its parent's grant. The grant digest enters the Run's
``authorization_epoch``, so revoking or re-issuing it changes the epoch every
frozen tool invocation was bound to.

Scope entries (tools, integrations) are patterns in the Skill allow-list
grammar: exact names, ``*`` wildcards, and ``*`` alone meaning "whatever the
requester is authorised for at call time" (the requester's own authority is
re-checked at every send). Concrete names are matched exactly as the tool
catalog matches Skill allow-lists (``is_tool_allowed``).

A revoked or expired grant fails every authority check of its Run, including
the effect reconciler's provider queries: an effect whose outcome is unknown
stays WAITING until a grant is re-issued or an operator resolves it.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from fnmatch import fnmatch
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.execution.serialization import canonical_json_bytes
from app.domain.services.tools.tool_names import is_tool_allowed

ANY = "*"
UNPINNED_DEFINITION = "unpinned"
# The grant digest covers exactly these fields, in a versioned envelope: adding
# a field to the model never silently changes the digest of stored grants.
GRANT_DIGEST_VERSION = "grant_digest_v1"
GRANT_DIGEST_V1_FIELDS = (
    "grant_id",
    "run_id",
    "tools",
    "kb_versions",
    "integrations",
    "budget",
    "expires_at",
    "issuer",
    "epoch",
)

_ScopeEntry = Annotated[str, Field(min_length=1, max_length=255)]
_BudgetKey = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]
_ExternalKey = Annotated[str, Field(min_length=1, max_length=64)]
_ExternalId = Annotated[str, Field(min_length=1, max_length=255)]


class _Immutable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _sorted_unique(value: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(value)))


class RunPrincipal(_Immutable):
    run_id: UUID
    requester_user_id: Annotated[str, Field(min_length=1, max_length=255)]
    team_id: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    purpose: Annotated[str, Field(min_length=1, max_length=32)]
    definition_pin_digest: Annotated[str, Field(min_length=1, max_length=128)]
    depth: int = Field(default=0, ge=0, le=16)
    # Reserved external IdP agent ids (Entra / Okta); stored and exported only.
    external_ids: dict[_ExternalKey, _ExternalId] = Field(default_factory=dict, max_length=8)

    @property
    def principal_id(self) -> str:
        return f"agent:{self.run_id}"


class DelegatedGrant(_Immutable):
    grant_id: UUID
    run_id: UUID
    tools: tuple[_ScopeEntry, ...] = Field(default=(), max_length=512)
    kb_versions: tuple[_ScopeEntry, ...] = Field(default=(), max_length=512)
    integrations: tuple[_ScopeEntry, ...] = Field(default=(), max_length=512)
    budget: dict[_BudgetKey, Annotated[int, Field(ge=0)]] = Field(
        default_factory=dict, max_length=32
    )
    expires_at: datetime
    issuer: Annotated[str, Field(min_length=1, max_length=255)]
    epoch: int = Field(default=1, ge=1)

    @field_validator("tools", "kb_versions", "integrations", mode="after")
    @classmethod
    def _canonical_set(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _sorted_unique(value)

    @field_validator("expires_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("grant expiry must be timezone-aware")
        return value.astimezone(UTC)

    @property
    def digest(self) -> str:
        """sha256 over the ``grant_digest_v1`` fields (scope sets sorted, expiry in UTC)."""
        values = self.model_dump(mode="json", include=set(GRANT_DIGEST_V1_FIELDS))
        envelope = {"version": GRANT_DIGEST_VERSION, **values}
        return hashlib.sha256(canonical_json_bytes(envelope)).hexdigest()

    def narrowed_to(self, parent: DelegatedGrant) -> DelegatedGrant:
        """This grant restricted to ``parent`` (a delegated child never widens)."""
        return self.model_copy(
            update={
                "tools": narrow_scope(self.tools, parent.tools),
                "kb_versions": narrow_scope(self.kb_versions, parent.kb_versions),
                "integrations": narrow_scope(self.integrations, parent.integrations),
                "budget": narrow_budget(self.budget, parent.budget),
                "expires_at": min(self.expires_at, parent.expires_at),
            }
        )

    def is_within(self, parent: DelegatedGrant) -> bool:
        return (
            all(_covered(entry, parent.tools) for entry in self.tools)
            and all(_covered(entry, parent.kb_versions) for entry in self.kb_versions)
            and all(_covered(entry, parent.integrations) for entry in self.integrations)
            and all(
                key in self.budget and self.budget[key] <= limit
                for key, limit in parent.budget.items()
            )
            and self.expires_at <= parent.expires_at
        )


def grant_id_for(run_id: UUID, epoch: int = 1) -> UUID:
    """Stable grant identity per Run and epoch (an admission retry reuses it)."""
    return uuid5(NAMESPACE_URL, f"opencitadel:run-grant:{run_id}:{epoch}")


def _covered(entry: str, parent: tuple[str, ...]) -> bool:
    """Whether every name ``entry`` admits is admitted by ``parent``.

    A concrete name is matched exactly like the catalog's Skill allow-list
    (``is_tool_allowed``); a ``*``-only pattern is covered by an equal or
    broader ``*`` pattern; a pattern with other glob characters (``?``, ``[``)
    only by itself.
    """
    if ANY in parent or entry in parent:
        return True
    if not any(char in entry for char in "*?["):
        return is_tool_allowed(entry, list(parent))
    if entry == ANY or any(char in entry for char in "?["):
        return False
    return any(
        ANY in pattern and "?" not in pattern and "[" not in pattern and fnmatch(entry, pattern)
        for pattern in parent
    )


def narrow_scope(child: tuple[str, ...], parent: tuple[str, ...]) -> tuple[str, ...]:
    if ANY in child:
        return _sorted_unique(parent)
    return _sorted_unique(tuple(entry for entry in child if _covered(entry, parent)))


def narrow_budget(child: dict[str, int], parent: dict[str, int]) -> dict[str, int]:
    """Per key the smaller limit; a key missing on one side is unlimited there."""
    keys = set(child) | set(parent)
    return {
        key: min(value for value in (child.get(key), parent.get(key)) if value is not None)
        for key in sorted(keys)
    }


def grant_scope(grant: DelegatedGrant | None) -> dict[str, list[str]] | None:
    """The JSON scope a Run authority carries for per-call grant checks."""
    if grant is None:
        return None
    return {
        "tools": list(grant.tools),
        "integrations": list(grant.integrations),
        "kb_versions": list(grant.kb_versions),
    }


def grant_permits(
    scope: dict | None,
    *,
    tool_name: str,
    integrations: tuple[str, ...] = (),
    kb_versions: tuple[str, ...] = (),
) -> bool:
    """Whether one tool call stays inside the Run's grant (``None``: a Run
    admitted before grants existed, governed by the requester checks alone)."""
    if scope is None:
        return True
    return (
        _covered(tool_name, tuple(scope["tools"]))
        and all(_covered(item, tuple(scope["integrations"])) for item in integrations)
        and all(_covered(item, tuple(scope["kb_versions"])) for item in kb_versions)
    )


def authority_proof(proof: dict, grant: DelegatedGrant | None, *, revoked: bool) -> dict:
    """The signed admission proof extended with the Run's grant.

    Its digest is the Run's ``authorization_epoch``. Runs admitted before
    grants existed have none and keep their proof (and epoch) unchanged.
    """
    if grant is None:
        return proof
    return {**proof, "grant_digest": grant.digest, "grant_revoked": revoked}


__all__ = [
    "ANY",
    "UNPINNED_DEFINITION",
    "DelegatedGrant",
    "RunPrincipal",
    "authority_proof",
    "grant_id_for",
    "grant_permits",
    "grant_scope",
    "narrow_budget",
    "narrow_scope",
]
