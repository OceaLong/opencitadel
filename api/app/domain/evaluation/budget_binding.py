"""Private durable budget control identities, not public scheduler/Batch DTOs."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictInt, field_validator, model_serializer, model_validator

from app.domain.evaluation.dataset import ImmutableModel
from app.domain.json_values import deep_freeze_json


class BudgetNamespace(ImmutableModel):
    id: UUID
    suite_version_id: UUID
    suite_fingerprint: str
    requester: dict
    token_budget: Annotated[StrictInt, Field(gt=0)]
    money_budget: Decimal | None
    case_ids: tuple[UUID, ...]
    config_versions: tuple[UUID, ...]
    judge_config_version: UUID
    repeat: Annotated[StrictInt, Field(ge=1, le=5)]
    mode: Literal["recorded", "isolated", "replay_full"]
    recording_versions: tuple[UUID, ...]
    environment_version: UUID | None
    policy_revision: str
    operations_revision: str
    inventory: str
    config_fingerprints: dict
    revision: Annotated[StrictInt, Field(ge=1)] = 1
    state: Literal["open", "closed"] = "open"

    @field_validator("requester", "config_fingerprints")
    @classmethod
    def freeze(cls, value):
        return deep_freeze_json(value)


class BudgetBindingSelection(ImmutableModel):
    namespace_id: UUID
    run_id: UUID
    source_entity_id: str = Field(min_length=1, max_length=255)
    case_id: UUID
    config_version_id: UUID
    subject_config_version_id: UUID
    repeat: Annotated[StrictInt, Field(ge=1, le=5)]


# A delegated child of an evaluation subject (``agent_delegate``): bound to its
# parent's namespace, work unit and execution slot, never a case of its own.
DELEGATION_SOURCE_TYPE = "delegation"


class BudgetRunBinding(BudgetBindingSelection):
    purpose: Literal["evaluation_subject", "evaluation_judge"]
    source_entity_type: Literal[
        "evaluation_recorded_case", "evaluation_isolated_case", "evaluation_judge", "delegation"
    ]
    requester: dict
    config_fingerprint: str
    candidate_proof: dict
    policy_digest: str
    policy_revision: str
    operations_revision: str
    # The delegating parent Run (delegation bindings only); omitted otherwise so
    # every case and judge binding body keeps its exact stored form.
    parent_run_id: UUID | None = None

    @field_validator("requester", "candidate_proof")
    @classmethod
    def freeze(cls, value):
        return deep_freeze_json(value)

    @model_validator(mode="after")
    def _delegation(self):
        delegated = self.source_entity_type == DELEGATION_SOURCE_TYPE
        if delegated != (self.parent_run_id is not None) or (
            delegated and self.purpose != "evaluation_subject"
        ):
            raise ValueError("budget_delegation_binding_invalid")
        return self

    @property
    def delegated(self) -> bool:
        return self.source_entity_type == DELEGATION_SOURCE_TYPE

    @model_serializer(mode="wrap")
    def _omit_parent(self, handler):
        data = handler(self)
        if data.get("parent_run_id") is None:
            data.pop("parent_run_id", None)
        return data
