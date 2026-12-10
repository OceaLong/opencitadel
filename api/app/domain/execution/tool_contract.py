"""Shared, versioned tool contracts and exact invocation approval subjects.

The recording contract remains the sole normalized tool descriptor. Version 1
retains its original wire shape and digest; version 2 adds execution semantics;
version 3 (phase 4) adds an explicit ``effect_contract.preview_capability``.
A version-2 contract never carries the preview capability, so every contract
that predates previews keeps its exact wire form and digest.
"""

from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_serializer, model_validator

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.dataset import ImmutableModel
from app.domain.execution.effect import EffectCapability
from app.domain.json_values import deep_freeze_json
from app.domain.models.tool_policy import (
    PreviewCapability,
    ToolEffect,
    ToolExecutionPolicy,
    ToolIdempotency,
)


class EffectContract(ImmutableModel):
    capability: EffectCapability = EffectCapability.MANUAL_ONLY
    execute: bool = True
    resolve: bool = False
    cancel: bool = False
    key_scope: str | None = None
    retention_seconds: int | None = Field(default=None, gt=0)
    conflict_rule: Literal["reject_changed_intent"] = "reject_changed_intent"
    not_found_means_not_applied: bool = False
    target_rule: Literal["all_arguments_v1"] = "all_arguments_v1"
    # Phase 4: what a ``tool.preview`` dry run of this tool produces. Omitted
    # from the wire at "none" (version-2 contracts); the version-3 contract
    # writes it explicitly (see ``RecordedContract._versioned_wire``).
    preview_capability: PreviewCapability = "none"

    @model_serializer(mode="wrap")
    def _stable_wire(self, handler):
        value = handler(self)
        if self.preview_capability == "none":
            value.pop("preview_capability", None)
        return value

    @model_validator(mode="after")
    def _coherent_capability(self):
        if self.capability in {"dedupe_resolve", "dedupe_only"} and (
            not self.key_scope or self.retention_seconds is None
        ):
            raise ValueError("durable key capability requires its scope and retention")
        if self.capability in {"dedupe_resolve", "resolve_only"} and not self.resolve:
            raise ValueError("resolve capability requires a resolver")
        return self


TOOL_RESULT_SCHEMA = {
    "type": "object",
    "required": ["success"],
    "properties": {
        "success": {"type": "boolean"},
        "data": {},
        "message": {"type": ["string", "null"]},
    },
    "additionalProperties": True,
}


class RecordedContract(ImmutableModel):
    name: str = Field(min_length=1)
    pack: str = Field(min_length=1)
    schema_body: dict
    policy: ToolExecutionPolicy
    connector_id: str | None = None
    source_name: str | None = None
    connector_bindings: dict[str, str] = Field(default_factory=dict)
    binding_revision: str = Field(min_length=1)
    authority_revision: str = Field(min_length=1)
    contract_schema_version: Literal[1, 2, 3] = 1
    implementation_revision: str | None = None
    output_schema: dict | None = None
    effect_contract: EffectContract | None = None

    @field_validator("schema_body", "connector_bindings", "output_schema", mode="after")
    @classmethod
    def immutable_metadata(cls, value):
        return deep_freeze_json(value) if value is not None else None

    @model_validator(mode="after")
    def _versioned_semantics(self):
        extra = (self.implementation_revision, self.output_schema, self.effect_contract)
        if self.contract_schema_version >= 2 and any(value is None for value in extra):
            raise ValueError("version 2 tool contract requires execution semantics")
        if self.contract_schema_version == 1 and any(value is not None for value in extra):
            raise ValueError("execution semantics require tool contract version 2")
        if self.contract_schema_version == 3 and (
            "preview_capability" not in self.effect_contract.model_fields_set
        ):
            raise ValueError("version 3 tool contract requires an explicit preview_capability")
        if self.contract_schema_version == 2 and self.effect_contract.preview_capability != "none":
            raise ValueError("a preview capability requires tool contract version 3")
        if (
            self.effect_contract is not None
            and self.effect_contract.capability == "native_safe"
            and self.pack in {"mcp", "a2a"}
        ):
            raise ValueError("remote contract cannot claim native recovery safety")
        return self

    @model_serializer(mode="wrap")
    def _versioned_wire(self, handler):
        value = handler(self)
        if self.contract_schema_version == 1:
            for key in (
                "contract_schema_version",
                "implementation_revision",
                "output_schema",
                "effect_contract",
            ):
                value.pop(key, None)
        elif self.contract_schema_version == 3:
            value["effect_contract"]["preview_capability"] = self.effect_contract.preview_capability
        return value

    @property
    def digest(self):
        return digest(self.model_dump(mode="json"))

    @property
    def arguments_schema(self):
        return self.schema_body["function"]["parameters"]

    @property
    def recovery_safe(self):
        return (
            self.contract_schema_version >= 2 and self.effect_contract.capability == "native_safe"
        )

    @property
    def requires_operation(self):
        # Remote read-only declarations are not a recovery capability. Journal
        # every invocation that cannot safely be repeated so an interrupted RPC
        # always has a scoped outcome record, even when it is not a business write.
        return not self.recovery_safe

    @property
    def is_pure_clarification(self):
        return (
            self.pack not in {"mcp", "a2a"}
            and self.recovery_safe
            and self.policy.effect == ToolEffect.INTERACTIVE
            and self.policy.approval_kind == "clarification"
        )


def execution_contract(contract: RecordedContract) -> RecordedContract:
    """Trusted local defaults. Remote annotations never promote recovery safety.

    A tool whose policy declares a preview capability becomes a version-3
    contract carrying it explicitly; every other tool stays version 2 (platform
    default ``preview_capability="none"``), byte-identical to before previews.
    Native packs declare their own; an MCP tool declares ``dry_run`` only when
    the pack found a usable ``x-preview`` companion at catalog build (server
    read-only annotation and an administrator ``read_only`` classification);
    A2A never previews.
    """
    if contract.contract_schema_version in {2, 3}:
        return contract
    native = contract.pack not in {"mcp", "a2a"}
    safe = native and contract.policy.idempotency == ToolIdempotency.SAFE
    declared = contract.policy.preview_capability
    preview = declared if native or (contract.pack == "mcp" and declared == "dry_run") else "none"
    effect = EffectContract(capability="native_safe" if safe else "manual_only").model_dump(
        mode="json"
    )
    if preview != "none":
        effect["preview_capability"] = preview
    return RecordedContract.model_validate(
        {
            **contract.model_dump(mode="json"),
            "contract_schema_version": 3 if preview != "none" else 2,
            "implementation_revision": f"{contract.pack}-tool-contract-v1"
            if native
            else "connector-adapter-v1",
            "output_schema": TOOL_RESULT_SCHEMA,
            "effect_contract": effect,
        }
    )


class ToolApprovalSubject(ImmutableModel):
    """The exact intent an approval authorizes.

    Version 2 (phase 4) additionally binds ``preview_digest``: the digest of the
    ``tool.preview`` dry run the reviewer saw. Version 1 never carries it and
    keeps its wire form and digest.
    """

    schema_version: Literal[1, 2] = 1
    invocation_id: UUID
    originating_activity_id: UUID
    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    contract_ref: str = Field(min_length=1)
    contract_object_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    arguments_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    authorization_epoch: str = Field(pattern=r"^[0-9a-f]{64}$")
    preview_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _versioned_preview(self):
        if (self.schema_version == 2) != (self.preview_digest is not None):
            raise ValueError("approval subject v2 binds exactly one preview digest")
        return self

    @model_serializer(mode="wrap")
    def _versioned_wire(self, handler):
        value = handler(self)
        if self.schema_version == 1:
            value.pop("preview_digest", None)
        return value

    @property
    def digest(self):
        return digest(self.model_dump(mode="json"))


class ToolContractChanged(ValueError):
    """No physical send occurred; the exact intent needs renewed authorization."""

    def __init__(self, reason="contract_changed"):
        self.reason = reason
        super().__init__(reason)


class ToolPreparationFailed(RuntimeError):
    """Infrastructure failed before a physical tool invocation was permitted."""
