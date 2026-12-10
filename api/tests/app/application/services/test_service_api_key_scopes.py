"""P4-06: service API key scopes, team binding and the legacy_full marker.

New keys must declare a non-empty set of known scopes (``a2a:invoke``,
``runs:read``, ``approvals:decide`` or ``kb:read:{id}``); an auditor may not
mint a key at all (never a write scope, and an auditor-owned key can never
authenticate); a key may be bound to a team only by one of its members.
Keys minted before scopes existed are ``legacy_full``: they keep their full
pre-upgrade behaviour and are flagged so the owner can narrow them.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.application.services.service_api_key_service import ServiceApiKeyService
from app.domain.errors import BadRequestError, ForbiddenError
from app.domain.models.scope import Principal
from app.domain.models.service_api_key import (
    SERVICE_KEY_SCOPES,
    WRITE_SCOPES,
    ServiceApiKey,
    is_known_scope,
)
from app.domain.models.team import TeamRole
from app.domain.models.user import GlobalRole
from app.interfaces.schemas.service_api_key import ServiceApiKeyResponse


def _uow():
    uow = MagicMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    uow.commit = AsyncMock()
    uow.service_api_key.save = AsyncMock()
    return uow


def _service(uow):
    hasher = MagicMock()
    hasher.generate.return_value = SimpleNamespace(
        key_hash="hash", prefix="oc_abc", plaintext="oc_abc_secret"
    )
    return ServiceApiKeyService(lambda: uow, hasher)


def _principal(role: GlobalRole = GlobalRole.USER, **teams: TeamRole) -> Principal:
    return Principal(user_id="u1", global_role=role, team_roles=teams)


def _create(service, principal, scopes, team_id=None):
    return asyncio.run(
        service.create_key(principal=principal, name="ci", scopes=scopes, team_id=team_id)
    )


def test_scope_vocabulary_matches_the_spec():
    assert SERVICE_KEY_SCOPES == ("a2a:invoke", "runs:read", "approvals:decide")
    assert frozenset({"a2a:invoke", "approvals:decide"}) == WRITE_SCOPES
    assert is_known_scope("kb:read:7f9c0e5e-2c55-4a39-9d55-1f1e3f0f7a10")
    for unknown in ("kb:read:", "kb:write:x", "a2a:*", "admin", "runs:read ", ""):
        assert not is_known_scope(unknown)


def test_allows_checks_declared_scopes_and_legacy_full_allows_everything():
    scoped = ServiceApiKey(
        owner_user_id="u1", name="ci", key_hash="h", prefix="p", scopes=("runs:read",)
    )
    assert scoped.allows("runs:read")
    assert not scoped.allows("a2a:invoke")
    legacy = ServiceApiKey(
        owner_user_id="u1", name="ci", key_hash="h", prefix="p", legacy_full=True
    )
    assert all(legacy.allows(scope) for scope in SERVICE_KEY_SCOPES)


def test_create_persists_normalized_scopes_and_team_and_returns_plaintext_once():
    uow = _uow()
    created = _create(
        _service(uow),
        _principal(**{"team-a": TeamRole.MEMBER}),
        ["runs:read", "a2a:invoke", "runs:read"],
        team_id="team-a",
    )
    saved: ServiceApiKey = uow.service_api_key.save.call_args.args[0]
    assert saved.scopes == ("a2a:invoke", "runs:read")
    assert saved.team_id == "team-a"
    assert saved.legacy_full is False
    assert created.plaintext == "oc_abc_secret"
    # Scopes are visible; the secret and its hash never are.
    shown = ServiceApiKeyResponse.from_domain(created.key).model_dump()
    assert shown["scopes"] == ["a2a:invoke", "runs:read"]
    assert shown["team_id"] == "team-a"
    assert shown["legacy_full"] is False
    assert "plaintext" not in shown
    assert "key_hash" not in shown


@pytest.mark.parametrize("scopes", [[], ["admin"], ["runs:read", "kb:read:"], ["a2a:*"]])
def test_new_key_without_scopes_or_with_unknown_scope_is_rejected(scopes):
    uow = _uow()
    with pytest.raises(BadRequestError):
        _create(_service(uow), _principal(), scopes)
    uow.service_api_key.save.assert_not_awaited()


async def test_auditor_cannot_mint_key_with_write_scope():
    for scope in sorted(WRITE_SCOPES):
        uow = _uow()
        with pytest.raises(ForbiddenError):
            await _service(uow).create_key(
                principal=_principal(GlobalRole.AUDITOR),
                name="audit",
                scopes=["runs:read", scope],
                team_id=None,
            )
        uow.service_api_key.save.assert_not_awaited()
    # Nor any key at all: authentication refuses every auditor-owned key, so
    # such a key could never be used.
    uow = _uow()
    with pytest.raises(ForbiddenError, match="审计员"):
        await _service(uow).create_key(
            principal=_principal(GlobalRole.AUDITOR),
            name="audit",
            scopes=["runs:read"],
            team_id=None,
        )
    uow.service_api_key.save.assert_not_awaited()


def test_key_cannot_be_bound_to_a_team_the_creator_is_not_in():
    uow = _uow()
    with pytest.raises(ForbiddenError):
        _create(
            _service(uow),
            _principal(**{"team-a": TeamRole.MEMBER}),
            ["a2a:invoke"],
            team_id="team-b",
        )
    uow.service_api_key.save.assert_not_awaited()


async def test_legacy_full_key_keeps_full_behavior_and_is_flagged():
    legacy = ServiceApiKey(
        owner_user_id="u1", name="old", key_hash="h", prefix="p", legacy_full=True
    )
    uow = _uow()
    uow.service_api_key.list_for_user = AsyncMock(return_value=[legacy])
    (listed,) = await _service(uow).list_keys("u1")
    assert listed.allows("a2a:invoke")
    assert listed.allows("runs:read")
    shown = ServiceApiKeyResponse.from_domain(listed)
    assert shown.legacy_full is True
    assert shown.scopes == []
