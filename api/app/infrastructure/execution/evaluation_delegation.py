"""Evaluation binding of a delegated child Run (decision 13).

An ``agent_delegate`` call of an evaluation subject admits its child in one
transaction with these rows, so the child can never spend or act outside the
parent's evaluation:

- a budget binding (source type ``delegation``) in the parent's namespace with
  the parent's case, configuration, candidate proof, policy and requester: the
  child's sends reserve against the same batch bucket, once;
- a lineage row in the parent's work unit under the parent's root: root-scoped
  effect checks cover the child's sends as the parent's own;
- a prepared execution lease that occupies no pool: the child runs inside the
  slot its parent holds (a subject limit of 1 never deadlocks);
- an environment binding on the isolated parent's lease: the child's tools
  resolve in the same environment, never real tools.

Recorded and replayed parents never reach this: their delegate call is served
from the recording.
"""

from app.domain.evaluation.budget_binding import DELEGATION_SOURCE_TYPE, BudgetRunBinding
from app.domain.models.scope import OwnerScope, Principal
from app.infrastructure.repositories.db_evaluation_environment_repository import (
    DBEvaluationEnvironmentRepository,
)
from app.infrastructure.repositories.db_evaluation_execution_repository import (
    DBEvaluationExecutionRepository,
)
from app.infrastructure.repositories.db_evaluation_lineage_repository import (
    DBEvaluationLineageRepository,
)
from app.infrastructure.repositories.db_evaluation_recording_repository import (
    DBEvaluationRecordingRepository,
)

BUDGET_UNAVAILABLE = "DELEGATION_EVALUATION_BUDGET_UNAVAILABLE"
SLOT_UNAVAILABLE = "DELEGATION_EVALUATION_SLOT_UNAVAILABLE"
ENVIRONMENT_UNAVAILABLE = "DELEGATION_EVALUATION_ENVIRONMENT_UNAVAILABLE"
REPLAYED_PARENT = "DELEGATION_EVALUATION_REPLAYED"


class EvaluationDelegationBinder:
    """Binds a delegated child of an evaluation subject inside its admission transaction."""

    async def bind(
        self, work, *, owner_scope, parent_run_id, child_run_id, delegation_id, tool_allowlist
    ):
        session = work.db_session
        repo = DBEvaluationExecutionRepository(session)
        parent = await repo.controls.binding(owner_scope, parent_run_id)
        if parent is None or parent.purpose != "evaluation_subject":
            raise ValueError(BUDGET_UNAVAILABLE)
        # Team checks use the immutable original requester (as every lease lock).
        scope = (
            OwnerScope.team(parent.requester["user_id"], owner_scope.team_id)
            if owner_scope.team_id
            else owner_scope
        )
        if await DBEvaluationRecordingRepository(session).binding(scope, parent_run_id):
            raise ValueError(REPLAYED_PARENT)
        # Namespace, then pools, then the parent's lease: the lease lock order.
        _, namespace, _, _, lease = await repo.lock(
            scope, parent_run_id, None, require_policy=False
        )
        await repo.authorize(scope, parent, namespace)
        if lease is None or lease["phase"] != "held":
            raise ValueError(SLOT_UNAVAILABLE)
        child = BudgetRunBinding.model_validate(
            {
                **parent.model_dump(mode="json"),
                "run_id": str(child_run_id),
                "source_entity_type": DELEGATION_SOURCE_TYPE,
                "source_entity_id": str(delegation_id),
                "parent_run_id": str(parent_run_id),
            }
        )
        await repo.controls.bind(scope, child)
        await DBEvaluationLineageRepository(session).link_delegated(scope, child.run_id)
        environments = DBEvaluationEnvironmentRepository(session)
        environment = await environments.binding(scope, parent_run_id)
        if environment is None:
            # Not replayed and not isolated: no environment the child's tools could
            # resolve in. Fail closed rather than reach real tools.
            raise ValueError(ENVIRONMENT_UNAVAILABLE)
        shared = await environments.lease(scope, environment["lease_id"], lock=True)
        if shared.state != "leased" or shared.generation != environment["generation"]:
            raise ValueError(ENVIRONMENT_UNAVAILABLE)
        # The child's isolated catalog is the parent's, narrowed to its delegation
        # allow-list (the environment refuses any other tool at send time).
        allowed = set(tool_allowlist)
        parent_admission = environment["admission"]
        await environments.bind(
            scope,
            child.run_id,
            shared,
            Principal.model_validate(environment["principal"]),
            {
                **parent_admission,
                "source_entity_type": DELEGATION_SOURCE_TYPE,
                "source_entity_id": str(delegation_id),
                "tool_names": [n for n in parent_admission["tool_names"] if n in allowed],
                "contracts": [c for c in parent_admission["contracts"] if c["name"] in allowed],
            },
        )
        return await repo.prepare_delegated(scope, child)


__all__ = ["EvaluationDelegationBinder"]
