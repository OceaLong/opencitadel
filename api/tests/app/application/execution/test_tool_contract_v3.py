"""Tool contract v3 (P4-04): ``EffectContract.preview_capability`` and subject v2.

Version 3 is the only contract version that carries a preview capability, and
it carries it explicitly. Version 2 contracts never carry it, so every contract
that predates previews keeps its exact digest (omitted at the default, like the
phase-3 policy fields). ``ToolApprovalSubject`` v2 binds the preview digest; v1
subjects keep their wire form and digest.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.execution.tool_contract import (
    EffectContract,
    RecordedContract,
    ToolApprovalSubject,
    execution_contract,
)
from app.domain.models.tool_policy import ToolExecutionPolicy
from app.domain.services.tools.file import FileTool
from app.domain.services.tools.shell import ShellTool

# Digests recorded before preview capabilities existed (2026-12-02).
SHELL_V2_DIGEST = "b7e0539cec972e0767300990320a173b2433c0291111e2c4873b3dfc6827c647"
READ_FILE_V2_DIGEST = "ea4e3682e5c9cd117dfadaf6ace931ba3a10542b4ddd75e25c9081ba64a83b0c"
SUBJECT_V1_DIGEST = "2397a12cb19a1bfba686238dccbef81578e71f3508b0339691952f8b1ff22a97"


def _native(cls, name: str, *, pack: str | None = None) -> RecordedContract:
    method = getattr(cls, name)
    return execution_contract(
        RecordedContract(
            name=name,
            pack=pack or cls.name,
            schema_body=method._tool_schema,
            policy=method._tool_policy,
            binding_revision="b",
            authority_revision="a",
        )
    )


def _subject(**updates) -> ToolApprovalSubject:
    return ToolApprovalSubject.model_validate(
        {
            "invocation_id": str(UUID(int=1)),
            "originating_activity_id": str(UUID(int=2)),
            "tool_call_id": "c",
            "tool_name": "t",
            "contract_ref": "r",
            "contract_object_digest": "1" * 64,
            "contract_digest": "2" * 64,
            "arguments_digest": "3" * 64,
            "target_digest": "4" * 64,
            "scope_digest": "5" * 64,
            "authorization_epoch": "6" * 64,
            **updates,
        }
    )


def test_recorded_contract_v3_requires_preview_capability_and_v2_rejects_it():
    v2 = _native(ShellTool, "shell_execute")
    body = v2.model_dump(mode="json")
    assert body["contract_schema_version"] == 2
    assert "preview_capability" not in body["effect_contract"]

    # v3 needs the capability explicitly, even when it is "none".
    implicit = {**body, "contract_schema_version": 3}
    with pytest.raises(ValidationError, match="preview_capability"):
        RecordedContract.model_validate(implicit)
    explicit_none = {
        **implicit,
        "effect_contract": {**body["effect_contract"], "preview_capability": "none"},
    }
    v3 = RecordedContract.model_validate(explicit_none)
    assert v3.model_dump(mode="json")["effect_contract"]["preview_capability"] == "none"
    diff = {
        **implicit,
        "effect_contract": {**body["effect_contract"], "preview_capability": "diff"},
    }
    assert RecordedContract.model_validate(diff).effect_contract.preview_capability == "diff"

    # v2 never carries a preview capability.
    with pytest.raises(ValidationError, match="preview"):
        RecordedContract.model_validate(
            {**body, "effect_contract": {**body["effect_contract"], "preview_capability": "diff"}}
        )


def test_pre_preview_v2_contract_digests_are_unchanged():
    assert _native(ShellTool, "shell_execute").digest == SHELL_V2_DIGEST
    assert _native(FileTool, "read_file").digest == READ_FILE_V2_DIGEST
    assert "preview_capability" not in EffectContract().model_dump(mode="json")


def test_execution_contract_declares_diff_for_file_writes_only():
    for name in ("write_file", "replace_in_file"):
        contract = _native(FileTool, name)
        assert contract.contract_schema_version == 3
        assert contract.effect_contract.preview_capability == "diff"
        # Round-trips through its own wire form (stored contract objects).
        assert RecordedContract.model_validate(contract.model_dump(mode="json")) == contract
        assert contract.requires_operation
    assert _native(FileTool, "read_file").contract_schema_version == 2
    assert _native(ShellTool, "shell_execute").effect_contract.preview_capability == "none"


def test_remote_contract_never_gets_a_preview_capability():
    policy = FileTool.write_file._tool_policy
    assert policy.preview_capability == "diff"
    remote = _native(FileTool, "write_file", pack="mcp")
    assert remote.contract_schema_version == 2
    assert remote.effect_contract.preview_capability == "none"


def test_policy_preview_capability_is_omitted_at_default():
    policy = ShellTool.shell_execute._tool_policy
    assert "preview_capability" not in policy.model_dump(mode="json")
    declared = FileTool.write_file._tool_policy.model_dump(mode="json")
    assert declared["preview_capability"] == "diff"
    assert ToolExecutionPolicy.model_validate(declared).preview_capability == "diff"


def test_approval_subject_v1_is_unchanged_and_v2_binds_the_preview_digest():
    v1 = _subject()
    assert v1.digest == SUBJECT_V1_DIGEST
    assert "preview_digest" not in v1.model_dump(mode="json")
    with pytest.raises(ValidationError):
        _subject(preview_digest="7" * 64)
    with pytest.raises(ValidationError):
        _subject(schema_version=2)
    v2 = _subject(schema_version=2, preview_digest="7" * 64)
    assert v2.model_dump(mode="json")["preview_digest"] == "7" * 64
    assert v2.digest != v1.digest
    assert _subject(schema_version=2, preview_digest="8" * 64).digest != v2.digest
