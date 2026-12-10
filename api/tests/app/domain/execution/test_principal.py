from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.execution.principal import (
    ANY,
    DelegatedGrant,
    RunPrincipal,
    authority_proof,
    grant_id_for,
    narrow_budget,
    narrow_scope,
)

RUN = UUID("10000000-0000-0000-0000-0000000000aa")
EXPIRES = datetime(2026, 12, 31, tzinfo=UTC)


def _grant(**changes) -> DelegatedGrant:
    values = {
        "grant_id": grant_id_for(RUN),
        "run_id": RUN,
        "tools": ("search_web", "read_file"),
        "kb_versions": ("kb-1@v1",),
        "integrations": ("mcp:jira",),
        "budget": {"run_tokens": 1000},
        "expires_at": EXPIRES,
        "issuer": "user-1",
        "epoch": 1,
    }
    return DelegatedGrant(**{**values, **changes})


def test_grant_digest_is_canonical_and_changes_with_tools():
    grant = _grant()
    reordered = _grant(tools=("read_file", "search_web", "read_file"))
    same_instant = _grant(expires_at=EXPIRES.astimezone(timezone(timedelta(hours=8))))

    assert grant.digest == reordered.digest == same_instant.digest
    assert len(grant.digest) == 64
    assert reordered.tools == ("read_file", "search_web")
    assert _grant(tools=("search_web",)).digest != grant.digest
    assert _grant(epoch=2).digest != grant.digest
    assert _grant(budget={"run_tokens": 999}).digest != grant.digest


def test_grant_requires_aware_expiry_and_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        _grant(expires_at=datetime(2026, 12, 31))  # noqa: DTZ001
    with pytest.raises(ValidationError):
        DelegatedGrant(**{**_grant().model_dump(), "scope": "all"})


def test_principal_id_is_the_run_agent_identity():
    principal = RunPrincipal(
        run_id=RUN,
        requester_user_id="user-1",
        purpose="production",
        definition_pin_digest="unpinned",
    )

    assert principal.principal_id == f"agent:{RUN}"
    assert principal.depth == 0
    assert principal.external_ids == {}


def test_grant_identity_is_stable_per_run_and_epoch():
    assert grant_id_for(RUN) == grant_id_for(RUN, 1)
    assert grant_id_for(RUN, 2) != grant_id_for(RUN)


def test_child_grant_is_narrowed_to_the_parent_and_never_widens():
    parent = _grant(
        tools=("read_file", "mcp_jira_*"),
        integrations=("mcp:jira",),
        budget={"run_tokens": 1000},
        expires_at=EXPIRES - timedelta(days=1),
    )
    child = _grant(
        tools=("read_file", "write_file", "mcp_jira_search", "mcp_*"),
        kb_versions=("kb-1@v1", "kb-2@v1"),
        integrations=(ANY,),
        budget={"run_tokens": 5000, "max_iterations": 4},
    )

    narrowed = child.narrowed_to(parent)

    assert narrowed.tools == ("mcp_jira_search", "read_file")
    assert narrowed.kb_versions == ("kb-1@v1",)
    assert narrowed.integrations == ("mcp:jira",)
    assert narrowed.budget == {"max_iterations": 4, "run_tokens": 1000}
    assert narrowed.expires_at == parent.expires_at
    assert narrowed.is_within(parent)
    assert not child.is_within(parent)


def test_scope_and_budget_narrowing_rules():
    assert narrow_scope(("a", "b"), (ANY,)) == ("a", "b")
    assert narrow_scope((ANY,), ("a",)) == ("a",)
    assert narrow_scope(("ab*",), ("a*",)) == ("ab*",)
    # Other glob characters are only covered by the same pattern.
    assert narrow_scope(("a?",), ("a*",)) == ()
    assert narrow_scope(("*",), ()) == ()
    assert narrow_budget({}, {"run_tokens": 5}) == {"run_tokens": 5}
    assert narrow_budget({"run_tokens": 3}, {}) == {"run_tokens": 3}


def test_authority_proof_keeps_grantless_runs_and_binds_the_grant():
    proof = {"kind": "user", "principal": {"user_id": "user-1"}}
    grant = _grant()

    assert authority_proof(proof, None, revoked=False) is proof
    bound = authority_proof(proof, grant, revoked=False)
    assert bound == {**proof, "grant_digest": grant.digest, "grant_revoked": False}
    assert authority_proof(proof, grant, revoked=True)["grant_revoked"] is True


def test_grant_digest_covers_the_versioned_v1_field_set():
    import hashlib

    from app.domain.execution.principal import GRANT_DIGEST_V1_FIELDS
    from app.domain.execution.serialization import canonical_json_bytes

    grant = _grant()
    envelope = {
        "version": "grant_digest_v1",
        **{field: grant.model_dump(mode="json")[field] for field in GRANT_DIGEST_V1_FIELDS},
    }
    assert set(GRANT_DIGEST_V1_FIELDS) == set(DelegatedGrant.model_fields)
    assert grant.digest == hashlib.sha256(canonical_json_bytes(envelope)).hexdigest()


SKILL_PATTERNS = (
    ["read_file"],
    ["mcp_*"],
    ["mcp_jira_*", "search_web"],
    ["read_?ile"],
    ["[rw]*_file"],
    ["a2a"],
    ["*"],
    [],
)
TOOL_NAMES = (
    "read_file",
    "write_file",
    "search_web",
    "mcp_jira_search",
    "mcp_mail_send",
    "call_remote_agent",
    "get_remote_agent_cards",
    "Read_File",
)


@pytest.mark.parametrize("patterns", SKILL_PATTERNS)
def test_grant_tool_coverage_agrees_with_the_catalog_allow_list(patterns):
    from app.domain.execution.principal import grant_permits
    from app.domain.services.tools.tool_names import expand_tool_patterns, is_tool_allowed

    scope = {"tools": expand_tool_patterns(patterns), "integrations": [], "kb_versions": []}
    for name in TOOL_NAMES:
        assert grant_permits(scope, tool_name=name) == is_tool_allowed(name, patterns), name
