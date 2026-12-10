"""In-memory Runtime Policy fakes for Cedar revision service and route tests."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.application.services.runtime_policy_service import RuntimePolicyService
from app.domain.runtime_policy import (
    ActiveExecutionPolicy,
    ActiveOperationsPolicy,
    CedarPolicyRevision,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    OperationsPolicy,
    OperationsPolicyRevision,
    RuntimePolicyHead,
    RuntimePolicyHeadConflictError,
    RuntimePolicyPair,
    RuntimePolicyUnavailableError,
    policy_digest,
)

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)

READ_ONLY_TOOL = {
    "name": "web_search",
    "family": "tool",
    "effect": "read_only",
    "capability": "native_safe",
    "idempotency": "idempotent",
    "approval": "never",
    "approval_kind": "standard",
    "exposure_tier": "core",
    "integration_kind": "native",
}


class InMemoryRuntimePolicyRepository:
    def __init__(self) -> None:
        execution = ExecutionPolicy()
        operations = OperationsPolicy()
        execution_id, operations_id = uuid4(), uuid4()
        self.head = RuntimePolicyHead(
            version=1,
            execution_revision_id=execution_id,
            operations_revision_id=operations_id,
            updated_by="seed",
            updated_at=NOW,
        )
        self.execution: dict[UUID, ExecutionPolicyRevision] = {
            execution_id: self._execution_revision(execution_id, 1, execution, "seed", "seed")
        }
        self.operations = OperationsPolicyRevision(
            id=operations_id,
            sequence=1,
            schema_version=1,
            policy=operations,
            digest=policy_digest(1, operations),
            created_by="seed",
            note="seed",
            created_at=NOW,
        )
        self.cedar: dict[str, CedarPolicyRevision] = {}
        self.writes = 0

    @staticmethod
    def _execution_revision(
        revision_id: UUID,
        sequence: int,
        policy: ExecutionPolicy,
        actor: str,
        note: str,
        restored_from_id: UUID | None = None,
    ) -> ExecutionPolicyRevision:
        return ExecutionPolicyRevision(
            id=revision_id,
            sequence=sequence,
            schema_version=1,
            policy=policy,
            digest=policy_digest(1, policy),
            created_by=actor,
            note=note,
            restored_from_id=restored_from_id,
            created_at=NOW,
        )

    @property
    def active_execution(self) -> ActiveExecutionPolicy:
        return ActiveExecutionPolicy(
            head=self.head, revision=self.execution[self.head.execution_revision_id]
        )

    async def load_active_pair(self) -> RuntimePolicyPair:
        return RuntimePolicyPair(
            execution=self.active_execution,
            operations=ActiveOperationsPolicy(head=self.head, revision=self.operations),
        )

    async def load_execution_revision(self, revision_id: UUID) -> ExecutionPolicyRevision:
        if revision_id not in self.execution:
            raise RuntimePolicyUnavailableError("Execution Policy revision is missing")
        return self.execution[revision_id]

    async def load_cedar_revision(self, digest: str) -> CedarPolicyRevision:
        if digest not in self.cedar:
            raise RuntimePolicyUnavailableError("Cedar policy revision is missing")
        return self.cedar[digest]

    def _activate(
        self,
        *,
        policy: ExecutionPolicy,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        actor: str,
        note: str,
        restored_from_id: UUID | None,
    ) -> ActiveExecutionPolicy:
        if (
            self.head.version != expected_head_version
            or self.head.execution_revision_id != expected_active_revision_id
        ):
            raise RuntimePolicyHeadConflictError(self.head)
        revision_id = uuid4()
        self.execution[revision_id] = self._execution_revision(
            revision_id,
            len(self.execution) + 1,
            policy,
            actor,
            note,
            restored_from_id,
        )
        self.head = self.head.model_copy(
            update={
                "version": self.head.version + 1,
                "execution_revision_id": revision_id,
                "updated_by": actor,
            }
        )
        self.writes += 1
        return self.active_execution

    async def create_and_activate_execution(self, **kwargs) -> ActiveExecutionPolicy:
        return self._activate(**kwargs)

    async def publish_cedar_and_activate_execution(
        self,
        *,
        text: str,
        schema_digest: str,
        cedar_digest: str,
        policy: ExecutionPolicy,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        actor: str,
        note: str,
    ) -> tuple[CedarPolicyRevision, ActiveExecutionPolicy]:
        assert policy.governance.cedar_revision_digest == cedar_digest
        active = self._activate(
            policy=policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor,
            note=note,
            restored_from_id=None,
        )
        revision = self.cedar.get(cedar_digest) or CedarPolicyRevision(
            id=uuid4(),
            sequence=len(self.cedar) + 1,
            schema_version=1,
            digest=cedar_digest,
            text=text,
            schema_digest=schema_digest,
            created_by=actor,
            note=note,
            created_at=NOW,
        )
        self.cedar[cedar_digest] = revision
        return revision, active


class RecordingAudit:
    def __init__(self) -> None:
        self.logs: list = []

    async def record(self, log) -> None:
        self.logs.append(log)


class RecordingHintPublisher:
    def __init__(self) -> None:
        self.calls = 0

    async def publish_changed(self, head_version: int) -> None:
        del head_version
        self.calls += 1


def cedar_service() -> tuple[
    RuntimePolicyService,
    InMemoryRuntimePolicyRepository,
    RecordingAudit,
    RecordingHintPublisher,
]:
    repository = InMemoryRuntimePolicyRepository()
    audit = RecordingAudit()
    publisher = RecordingHintPublisher()
    service = RuntimePolicyService(
        repository=repository,
        audit_service=audit,
        hint_publisher=publisher,
    )
    return service, repository, audit, publisher


__all__ = [
    "NOW",
    "READ_ONLY_TOOL",
    "InMemoryRuntimePolicyRepository",
    "RecordingAudit",
    "RecordingHintPublisher",
    "cedar_service",
]
