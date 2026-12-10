from __future__ import annotations

import pytest

from app.domain.services.policy.engine import (
    CedarPolicyEngine,
    PolicyCompileError,
    PolicyEngineUnavailable,
    compile_policies,
    validate_policy_text,
)

DIGEST = "sha256:" + "0" * 64
SCHEMA = """
entity User;
entity Agent;
action "invoke" appliesTo {
  principal: User,
  resource: Agent,
  context: { stage: String }
};
"""


def _req(stage: str) -> dict:
    return {
        "principal": 'User::"u1"',
        "action": 'Action::"invoke"',
        "resource": 'Agent::"a1"',
        "context": {"stage": stage},
    }


_PERMIT_INVOKE = '@id("p1") permit(principal, action, resource) when { context.stage == "invoke" };'


def test_compile_rejects_syntax_error() -> None:
    with pytest.raises(PolicyCompileError):
        compile_policies("permit(", revision_digest=DIGEST, schema_text=SCHEMA)


def test_compile_rejects_invalid_schema() -> None:
    with pytest.raises(PolicyCompileError):
        compile_policies(_PERMIT_INVOKE, revision_digest=DIGEST, schema_text="entity (")


def test_compile_rejects_duplicate_policy_id() -> None:
    text = _PERMIT_INVOKE + "\n" + _PERMIT_INVOKE
    with pytest.raises(PolicyCompileError, match="p1"):
        compile_policies(text, revision_digest=DIGEST, schema_text=SCHEMA)


def test_validate_reports_unknown_attribute() -> None:
    errors = validate_policy_text(
        "permit(principal, action, resource) when { context.nope == 1 };",
        schema_text=SCHEMA,
    )
    assert errors
    assert "nope" in errors[0]


def test_validate_passes_for_valid_policy() -> None:
    assert validate_policy_text(_PERMIT_INVOKE, schema_text=SCHEMA) == ()


def test_compile_exposes_policy_ids_and_digest() -> None:
    compiled = compile_policies(
        _PERMIT_INVOKE + "\npermit(principal, action, resource) when { false };",
        revision_digest=DIGEST,
        schema_text=SCHEMA,
    )
    assert compiled.revision_digest == DIGEST
    assert compiled.policy_ids == ("p1", "policy1")


def test_authorize_stages_returns_reasons_in_request_order() -> None:
    compiled = compile_policies(_PERMIT_INVOKE, revision_digest=DIGEST, schema_text=SCHEMA)
    results = CedarPolicyEngine().authorize_stages(
        requests=(_req("invoke"), _req("auto")), compiled=compiled, entities=[]
    )
    assert [r.allowed for r in results] == [True, False]
    assert [r.stage for r in results] == ["invoke", "auto"]
    assert results[0].reasons == ("p1",)
    assert results[1].reasons == ()


def test_forbid_reason_uses_annotation_id() -> None:
    text = _PERMIT_INVOKE + '\n@id("f1") forbid(principal, action, resource);'
    compiled = compile_policies(text, revision_digest=DIGEST, schema_text=SCHEMA)
    (result,) = CedarPolicyEngine().authorize_stages(
        requests=(_req("invoke"),), compiled=compiled, entities=[]
    )
    assert result.allowed is False
    assert result.reasons == ("f1",)


def test_malformed_request_is_unavailable_not_allow() -> None:
    compiled = compile_policies(_PERMIT_INVOKE, revision_digest=DIGEST, schema_text=SCHEMA)
    with pytest.raises(PolicyEngineUnavailable):
        CedarPolicyEngine().authorize_stages(
            requests=({"principal": "bad"},), compiled=compiled, entities=[]
        )


def test_engine_error_is_deny_not_allow(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_a: object, **_k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.domain.services.policy.engine.is_authorized_batch", _raise)
    compiled = compile_policies(_PERMIT_INVOKE, revision_digest=DIGEST, schema_text=SCHEMA)
    with pytest.raises(PolicyEngineUnavailable):
        CedarPolicyEngine().authorize_stages(
            requests=(_req("invoke"),), compiled=compiled, entities=[]
        )


_LEVEL_SCHEMA = """
entity User;
entity Agent { level: Long };
action "invoke" appliesTo {
  principal: User,
  resource: Agent,
  context: { stage: String }
};
"""
_ERRORING_FORBID = (
    '@id("allow") permit(principal, action, resource);\n'
    '@id("deny") forbid(principal, action, resource) when { resource.level > 0 };'
)


def test_erroring_forbid_denies_when_entity_missing() -> None:
    compiled = compile_policies(_ERRORING_FORBID, revision_digest=DIGEST, schema_text=_LEVEL_SCHEMA)
    (result,) = CedarPolicyEngine().authorize_stages(
        requests=(_req("invoke"),), compiled=compiled, entities=[]
    )
    assert result.allowed is False
    assert result.errors
    assert "policy `deny`" in result.errors[0]
    assert "policy1" not in result.errors[0]


def test_erroring_forbid_denies_when_attribute_type_wrong() -> None:
    compiled = compile_policies(_ERRORING_FORBID, revision_digest=DIGEST, schema_text=_LEVEL_SCHEMA)
    entities = [{"uid": {"type": "Agent", "id": "a1"}, "attrs": {"level": "bad"}, "parents": []}]
    (result,) = CedarPolicyEngine().authorize_stages(
        requests=(_req("invoke"),), compiled=compiled, entities=entities
    )
    assert result.allowed is False


def test_context_type_mismatch_against_schema_denies() -> None:
    compiled = compile_policies(_PERMIT_INVOKE, revision_digest=DIGEST, schema_text=SCHEMA)
    bad = {**_req("invoke"), "context": {"stage": 1}}
    (result,) = CedarPolicyEngine().authorize_stages(
        requests=(bad,), compiled=compiled, entities=[]
    )
    assert result.allowed is False
    assert result.errors


def test_relabel_does_not_touch_entity_ids_that_look_like_policy_ids() -> None:
    compiled = compile_policies(_ERRORING_FORBID, revision_digest=DIGEST, schema_text=_LEVEL_SCHEMA)
    request = {**_req("invoke"), "resource": 'Agent::"policy0"'}
    (result,) = CedarPolicyEngine().authorize_stages(
        requests=(request,), compiled=compiled, entities=[]
    )
    assert result.allowed is False
    assert "policy `deny`" in result.errors[0]
    assert 'Agent::"policy0"' in result.errors[0]
