"""Administrator-facing Runtime Policy revision orchestration."""

from __future__ import annotations

import asyncio
import logging
import random as _random
from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.application.ports.streams import RuntimePolicyHintPublisher
from app.application.services.audit_service import AuditService
from app.application.services.egress_policy_publisher import (
    EgressPolicyPublisher,
    EgressPublishOutcome,
    EgressPublishResult,
)
from app.domain.errors import ForbiddenError
from app.domain.models.audit_log import AuditLog
from app.domain.models.scope import Principal
from app.domain.repositories.runtime_policy_repository import RuntimePolicyRepository
from app.domain.runtime_policy import (
    CEDAR_SCHEMA_DIGEST,
    ActiveExecutionPolicy,
    ActiveOperationsPolicy,
    CedarPolicyInvalidError,
    CedarPolicyRevision,
    ExecutionPolicy,
    ExecutionPolicyRevision,
    OperationsPolicy,
    OperationsPolicyRevision,
    RuntimePolicyUnavailableError,
    cedar_revision_digest,
    validate_cedar_text,
)
from app.domain.services.policy.baseline import effective_policy_text

logger = logging.getLogger(__name__)


class CurrentCedarPolicy(BaseModel):
    """The Cedar policy the active Execution Policy evaluates calls against.

    ``workspace_text`` is the published workspace revision (editable; ``None``
    while only the built-in text applies). ``effective_text`` is the read-only
    composition: the built-in text of ``tiers`` for the family followed by the
    workspace text. ``digest`` addresses ``effective_text`` and equals the
    ``policy_revision_digest`` runtime decisions report.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["builtin", "published"]
    tiers: Literal["baseline", "template"]
    workspace_text: str | None
    effective_text: str
    digest: str
    schema_digest: str
    revision: CedarPolicyRevision | None = None


class RuntimePolicyService:
    """Owns typed admin reads and post-commit mutation side effects."""

    def __init__(
        self,
        *,
        repository: RuntimePolicyRepository,
        audit_service: AuditService,
        hint_publisher: RuntimePolicyHintPublisher,
        egress_publisher: EgressPolicyPublisher | None = None,
    ) -> None:
        self._repository = repository
        self._audit = audit_service
        self._hint_publisher = hint_publisher
        self._egress_publisher = egress_publisher

    @property
    def egress_publishing_enabled(self) -> bool:
        return self._egress_publisher is not None

    async def sync_egress_policy(self, *, trigger: str = "startup") -> EgressPublishResult | None:
        """Publish the active Operations Policy egress mode (startup, re-sync).

        Recovers a proxy whose configuration was lost, reseeded or drifted
        (Helm rollback, manual edit, GitOps); identical content is left
        untouched. Never raises for publication failures: the proxy keeps its
        previous configuration and the failure is logged and audited.
        """
        if self._egress_publisher is None:
            return None
        active = await self.get_active_operations()
        return await self._publish_egress(active, actor_user_id=None, trigger=trigger)

    async def run_egress_resync(
        self,
        *,
        interval_seconds: float = 300.0,
        jitter: float = 0.2,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        random: Callable[[], float] = _random.random,
    ) -> None:
        """Re-publish the active egress mode every ``interval_seconds`` (+/- jitter)."""
        if self._egress_publisher is None:
            return
        while True:
            await sleep(interval_seconds * (1 + jitter * (2 * random() - 1)))
            try:
                await self.sync_egress_policy(trigger="resync")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("egress proxy policy re-sync failed; retrying next interval")

    async def get_active_execution(self) -> ActiveExecutionPolicy:
        return (await self._repository.load_active_pair()).execution

    async def get_active_operations(self) -> ActiveOperationsPolicy:
        return (await self._repository.load_active_pair()).operations

    async def list_execution_revisions(
        self,
        *,
        limit: int,
        offset: int,
    ) -> list[ExecutionPolicyRevision]:
        return await self._repository.list_execution_revisions(limit=limit, offset=offset)

    async def list_operations_revisions(
        self,
        *,
        limit: int,
        offset: int,
    ) -> list[OperationsPolicyRevision]:
        return await self._repository.list_operations_revisions(limit=limit, offset=offset)

    async def create_execution(
        self,
        *,
        policy: ExecutionPolicy,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        note: str,
        actor_user_id: str,
    ) -> ActiveExecutionPolicy:
        await self._require_cedar_reference(policy)
        active = await self._repository.create_and_activate_execution(
            policy=policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor_user_id,
            note=note,
            restored_from_id=None,
        )
        await self._after_execution_mutation(active, actor_user_id=actor_user_id)
        return active

    async def create_operations(
        self,
        *,
        policy: OperationsPolicy,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        note: str,
        actor_user_id: str,
    ) -> ActiveOperationsPolicy:
        active = await self._repository.create_and_activate_operations(
            policy=policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor_user_id,
            note=note,
            restored_from_id=None,
        )
        await self._after_operations_mutation(active, actor_user_id=actor_user_id)
        return active

    async def restore_execution(
        self,
        *,
        revision_id: UUID,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        note: str,
        actor_user_id: str,
    ) -> ActiveExecutionPolicy:
        source = await self._repository.load_execution_revision(revision_id)
        await self._require_cedar_reference(source.policy)
        active = await self._repository.create_and_activate_execution(
            policy=source.policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor_user_id,
            note=note,
            restored_from_id=source.id,
        )
        await self._after_execution_mutation(active, actor_user_id=actor_user_id)
        return active

    async def restore_operations(
        self,
        *,
        revision_id: UUID,
        expected_head_version: int,
        expected_active_revision_id: UUID,
        note: str,
        actor_user_id: str,
    ) -> ActiveOperationsPolicy:
        source = await self._repository.load_operations_revision(revision_id)
        active = await self._repository.create_and_activate_operations(
            policy=source.policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor_user_id,
            note=note,
            restored_from_id=source.id,
        )
        await self._after_operations_mutation(active, actor_user_id=actor_user_id)
        return active

    @staticmethod
    def validate_cedar(text: str) -> tuple[str, ...]:
        return validate_cedar_text(text)

    async def get_cedar(self, digest: str) -> CedarPolicyRevision:
        return await self._repository.load_cedar_revision(digest)

    async def get_current_cedar(self, *, actor: Principal) -> CurrentCedarPolicy:
        """Policy text is visible to administrators and auditors only."""
        if not (actor.is_admin or actor.is_auditor):
            await self._audit.record(
                AuditLog(
                    actor_user_id=actor.user_id,
                    action="runtime_policy.cedar.read_denied",
                    resource_type="runtime_policy_cedar_revision",
                    metadata={"reason": "admin_or_auditor_required"},
                )
            )
            raise ForbiddenError("需要管理员或审计员权限")
        return await self.resolve_cedar(family="tool")

    async def resolve_cedar(self, *, family: Literal["tool", "remediation"]) -> CurrentCedarPolicy:
        """The effective policy set new Runs evaluate (built-in ``tiers`` + workspace text)."""
        governance = (await self.get_active_execution()).revision.policy.governance
        revision = (
            await self.get_cedar(governance.cedar_revision_digest)
            if governance.cedar_revision_digest is not None
            else None
        )
        text = effective_policy_text(
            tiers=governance.tiers,
            family=family,
            workspace_text=revision.text if revision is not None else None,
        )
        return CurrentCedarPolicy(
            source="published" if revision is not None else "builtin",
            tiers=governance.tiers,
            workspace_text=revision.text if revision is not None else None,
            effective_text=text,
            digest=cedar_revision_digest(text),
            schema_digest=CEDAR_SCHEMA_DIGEST,
            revision=revision,
        )

    async def publish_cedar(
        self,
        *,
        text: str,
        note: str,
        actor_user_id: str,
        expected_head_version: int,
        expected_active_revision_id: UUID,
    ) -> ActiveExecutionPolicy:
        """Validate, store the revision and activate an Execution Policy naming it.

        The Cedar row, the derived execution revision and the head CAS commit
        in one repository transaction.
        """
        errors = self.validate_cedar(text)
        if errors:
            raise CedarPolicyInvalidError(errors)
        digest = cedar_revision_digest(text)
        base = await self._repository.load_execution_revision(expected_active_revision_id)
        governance = base.policy.governance.model_copy(update={"cedar_revision_digest": digest})
        policy = ExecutionPolicy.model_validate(
            {
                **base.policy.model_dump(mode="json"),
                "governance": governance.model_dump(mode="json"),
            }
        )
        revision, active = await self._repository.publish_cedar_and_activate_execution(
            text=text,
            schema_digest=CEDAR_SCHEMA_DIGEST,
            cedar_digest=digest,
            policy=policy,
            expected_head_version=expected_head_version,
            expected_active_revision_id=expected_active_revision_id,
            actor=actor_user_id,
            note=note,
        )
        await self._audit.record(
            AuditLog(
                actor_user_id=actor_user_id,
                action="runtime_policy.cedar.publish",
                resource_type="runtime_policy_cedar_revision",
                resource_id=str(revision.id),
                metadata={
                    "cedar_digest": revision.digest,
                    "schema_digest": revision.schema_digest,
                    "head_version": active.head.version,
                    "execution_revision_id": str(active.revision.id),
                    "execution_digest": active.revision.digest,
                },
            )
        )
        await self._publish_hint(active.head.version)
        return active

    async def _require_cedar_reference(self, policy: ExecutionPolicy) -> None:
        digest = policy.governance.cedar_revision_digest
        if digest is None:
            return
        try:
            await self._repository.load_cedar_revision(digest)
        except RuntimePolicyUnavailableError as exc:
            raise CedarPolicyInvalidError((f"unknown Cedar revision digest {digest}",)) from exc

    async def _after_execution_mutation(
        self,
        active: ActiveExecutionPolicy,
        *,
        actor_user_id: str,
    ) -> None:
        await self._record_mutation(
            kind="execution",
            active=active,
            actor_user_id=actor_user_id,
        )

    async def _after_operations_mutation(
        self,
        active: ActiveOperationsPolicy,
        *,
        actor_user_id: str,
    ) -> None:
        await self._record_mutation(
            kind="operations",
            active=active,
            actor_user_id=actor_user_id,
        )
        await self._publish_egress(active, actor_user_id=actor_user_id)

    async def _publish_egress(
        self,
        active: ActiveOperationsPolicy,
        *,
        actor_user_id: str | None,
        trigger: str = "mutation",
    ) -> EgressPublishResult | None:
        publisher = self._egress_publisher
        if publisher is None:
            return None
        result = await publisher.publish(active.revision.policy, version=active.head.version)
        overwrote_version: int | None = None
        if result.outcome is EgressPublishOutcome.STALE:
            # PostgreSQL is the source of truth. The guard only protects a
            # newer published head; a stored version above the current DB
            # head (database restore/rollback) is overwritten with the head.
            fresh = await self.get_active_operations()
            stored = result.stored_version
            if stored is not None and fresh.head.version < stored:
                logger.warning(
                    "egress proxy carries policy version %s above the database head %s; "
                    "overwriting it with the head",
                    stored,
                    fresh.head.version,
                )
                overwrote_version = stored
                active = fresh
                result = await publisher.publish(
                    fresh.revision.policy,
                    version=fresh.head.version,
                    overwrite_version=stored,
                )
            elif stored is not None and fresh.head.version > stored:
                # This process held an old head but the database has moved
                # past what the proxy carries: publish the current head.
                active = fresh
                result = await publisher.publish(fresh.revision.policy, version=fresh.head.version)
            else:
                # Equal head: another replica already published the current
                # head (a harmless race); otherwise an unexpected state.
                refuse_log = logger.warning if fresh.head.version == stored else logger.error
                refuse_log(
                    "egress proxy policy publish refused: proxy carries version %s, this "
                    "process published version %s (database head %s)",
                    stored,
                    active.head.version,
                    fresh.head.version,
                )
        if result.outcome is EgressPublishOutcome.UNCHANGED:
            return result
        if trigger != "mutation":
            log = logger.error if result.outcome is EgressPublishOutcome.FAILED else logger.info
            log(
                "egress proxy policy %s: outcome=%s mode=%s previous_mode=%s",
                trigger,
                result.outcome.value,
                result.mode,
                result.previous_mode,
            )
        try:
            await self._audit.record(
                AuditLog(
                    actor_user_id=actor_user_id,
                    action="runtime_policy.egress_proxy.publish",
                    resource_type="runtime_policy_operations_revision",
                    resource_id=str(active.revision.id),
                    metadata={
                        "trigger": trigger,
                        "revision_id": str(active.revision.id),
                        "head_version": active.head.version,
                        "mode": result.mode,
                        "previous_mode": result.previous_mode,
                        "mode_changed": result.mode_changed,
                        "domain_count": result.domain_count,
                        "outcome": result.outcome.value,
                        "stored_version": result.stored_version,
                        "overwrote_version": overwrote_version,
                        "error": result.error,
                    },
                )
            )
        except Exception:
            if trigger == "mutation":
                raise
            logger.exception("egress proxy policy audit failed (%s)", trigger)
        return result

    async def _record_mutation(
        self,
        *,
        kind: str,
        active: ActiveExecutionPolicy | ActiveOperationsPolicy,
        actor_user_id: str,
    ) -> None:
        restored_from_id = active.revision.restored_from_id
        action = "restore" if restored_from_id is not None else "activate"
        await self._audit.record(
            AuditLog(
                actor_user_id=actor_user_id,
                action=f"runtime_policy.{kind}.{action}",
                resource_type=f"runtime_policy_{kind}_revision",
                resource_id=str(active.revision.id),
                metadata={
                    "head_version": active.head.version,
                    "revision_id": str(active.revision.id),
                    "digest": active.revision.digest,
                    "restored_from_id": (
                        str(restored_from_id) if restored_from_id is not None else None
                    ),
                },
            )
        )
        await self._publish_hint(active.head.version)

    async def _publish_hint(self, head_version: int) -> None:
        try:
            await self._hint_publisher.publish_changed(head_version)
        except (OSError, RuntimeError, ValueError):
            # PostgreSQL revision and audit writes are already authoritative.
            return


__all__ = ["CurrentCedarPolicy", "RuntimePolicyService"]
