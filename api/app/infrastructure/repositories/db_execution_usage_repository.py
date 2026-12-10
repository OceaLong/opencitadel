"""Scoped immutable receipts in caller-owned transactions; no view dependencies."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.application.execution import activity_types
from app.application.execution.view_facts import attempt_key
from app.domain.execution.principal import authority_proof, grant_scope
from app.domain.models.execution_usage import content_revision
from app.domain.repositories.execution_usage_repository import AuthorityUnavailable
from app.infrastructure.execution.postgres_run_principals import PostgresRunPrincipalStore
from app.infrastructure.repositories.db_physical_requester_repository import (
    DBPhysicalRequesterRepository,
)
from app.infrastructure.repositories.db_resource_pin_repository import scope_params

# Provider response-time evidence in milliseconds; queue wait is projected later.
_LATENCY_KEYS = frozenset({"ttft_ms", "stream_ms", "total_ms"})


def encoded(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


class DBExecutionUsageRepository:
    def __init__(self, session, *, signing_secret=None):
        self.session, self.signing_secret = session, signing_secret

    async def tool_intent_refresh_target(self, scope, run_id, activity_id, subject_digest):
        from app.domain.errors import ConflictError, NotFoundError

        row = (
            (
                await self.session.execute(
                    text("""
            SELECT * FROM public.opencitadel_tool_intent_state(:scope,:run,:activity)
        """),
                    {**scope_params(scope), "run": str(run_id), "activity": activity_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFoundError("Tool intent not found")
        if row["subject_digest"] != subject_digest:
            raise ConflictError("Tool intent subject changed")
        if row["status"] != "failed" or row["failure_code"] not in {
            "TOOL_CONTRACT_CHANGED",
            "TOOL_AUTHORIZATION_CHANGED",
            "TOOL_INTENT_REFRESH_FAILED",
        }:
            raise ConflictError("Tool intent is not eligible for renewal")

    async def tool_intent_refresh_status(self, scope, run_id, activity_id, command_id):
        from app.domain.errors import NotFoundError

        row = (
            (
                await self.session.execute(
                    text("""
            SELECT status,rejection_code FROM execution_command_inbox
            WHERE command_id=:command AND command_type='RefreshToolIntent' AND stream_type='run'
              AND stream_id=:run AND payload->>'activity_id'=:activity
              AND ((CAST(:team AS text) IS NOT NULL AND team_id=:team)
                   OR (CAST(:team AS text) IS NULL AND owner_user_id=:owner AND team_id IS NULL))
        """),
                    {
                        **scope_params(scope),
                        "run": str(run_id),
                        "activity": str(activity_id),
                        "command": command_id,
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFoundError("Refresh request not found")
        return {
            "command_id": command_id,
            "status": "rejected"
            if row["rejection_code"] or row["status"] == "dead_lettered"
            else "applied"
            if row["status"] == "accepted"
            else "pending",
        }

    async def approval_subject(self, scope, run_id, approval_id):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT * FROM public.opencitadel_approval_subject(:scope,:run,:approval)
        """),
                    {**scope_params(scope), "run": str(run_id), "approval": str(approval_id)},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ValueError("approval is unavailable")
        return row["subject_digest"]

    async def approval_quorum(self, scope, run_id, approval_id):
        """Earlier approved votes on ``approval_id``, from the event stream and the inbox.

        The approvers of the latest ``ApprovalQuorumProgress`` (what the Run's
        ``approval_quorum`` holds) plus approved decisions not yet applied,
        never the asynchronous projection; each with the voter's current
        global role and status.
        """
        from app.domain.repositories.execution_usage_repository import QuorumVoter

        rows = (
            (
                await self.session.execute(
                    text("""
            SELECT * FROM public.opencitadel_approval_quorum(:scope,:run,:approval)
        """),
                    {**scope_params(scope), "run": str(run_id), "approval": str(approval_id)},
                )
            )
            .mappings()
            .all()
        )
        return tuple(
            QuorumVoter(
                user_id=str(row["user_id"]),
                global_role=row["global_role"],
                status=row["status"],
            )
            for row in rows
            if row["user_id"]
        )

    async def run_requester(self, scope, run_id) -> str | None:
        """The user whose signed admission started the Run, or None.

        Read from the Run's admission ``physical_requester`` proof (for a
        remediation Run: the user who proposed it). A system-admitted Run has
        no user requester (None); an admission without a proof raises
        ``LookupError``; a proof that does not verify raises ``PermissionError``.
        """
        from app.infrastructure.repositories.db_physical_requester_repository import (
            DBPhysicalRequesterRepository,
        )

        admitted = await self.session.scalar(
            text(
                "SELECT body FROM execution_configurations WHERE scope_key=:scope AND run_id=:run "
                "AND body->>'stage'='admission' ORDER BY created_at,id LIMIT 1"
            ),
            {**scope_params(scope), "run": run_id},
        )
        if admitted is None or "physical_requester" not in admitted:
            raise LookupError("invocation_requester_proof_required")
        requester = DBPhysicalRequesterRepository(self.session, signing_secret=self.signing_secret)
        try:
            proof = requester.verify(admitted["physical_requester"], scope=scope, run_id=run_id)
        except (ValueError, TypeError, KeyError) as error:
            raise PermissionError("invocation_requester_proof_invalid") from error
        if proof["kind"] != "user":
            return None
        return str(proof["principal"]["user_id"])

    async def invocation_authority(self, scope, run_id, *, lock=False):
        """See ``_invocation_authority``; a database fault is ``AuthorityUnavailable``."""
        try:
            return await self._invocation_authority(scope, run_id, lock=lock)
        except SQLAlchemyError as error:
            raise AuthorityUnavailable("invocation_authority_unavailable") from error

    async def _invocation_authority(self, scope, run_id, *, lock=False):
        """Reuse signed admission provenance and the current principal predicate.

        The proof also binds the Run's delegated grant (``grant_digest``,
        ``grant_revoked``), so its digest -- the ``authorization_epoch`` every
        frozen invocation carries -- changes when the grant is revoked or
        re-issued. A revoked or expired grant fails closed (``PermissionError``):
        no frozen invocation verifies and no new one can be frozen. ``lock``
        holds the grant row against a concurrent revocation until the caller's
        transaction ends. Runs admitted before grants existed keep their proof.
        """
        from app.domain.evaluation.configuration import digest
        from app.domain.models.scope import OwnerScope, Principal

        admitted = (
            (
                await self.session.execute(
                    text(
                        "SELECT body FROM execution_configurations WHERE scope_key=:scope AND run_id=:run "
                        "AND body->>'stage'='admission' ORDER BY created_at,id LIMIT 1"
                    ),
                    {**scope_params(scope), "run": run_id},
                )
            )
            .mappings()
            .first()
        )
        requester = DBPhysicalRequesterRepository(self.session, signing_secret=self.signing_secret)
        if admitted is None or "physical_requester" not in admitted["body"]:
            raise PermissionError("invocation_requester_proof_required")
        try:
            proof = requester.verify(
                admitted["body"]["physical_requester"], scope=scope, run_id=run_id
            )
        except (ValueError, TypeError, KeyError) as error:
            raise PermissionError("invocation_requester_proof_invalid") from error
        if proof["kind"] == "user":
            principal = Principal.model_validate(proof["principal"])
            scope = (
                OwnerScope.team(principal.user_id, scope.team_id)
                if scope.team_id
                else OwnerScope.personal(principal.user_id)
            )
            await self.authorize_principal(scope, principal, lock=lock)
        elif proof["kind"] != "system" or not proof.get("actor"):
            raise PermissionError("invocation_requester_proof_invalid")
        status = await PostgresRunPrincipalStore(self.session).grant_status(
            UUID(str(run_id)), lock=lock
        )
        grant, revoked = status if status is not None else (None, False)
        if revoked:
            raise PermissionError("run_grant_revoked")
        if grant is not None and grant.expires_at <= datetime.now(UTC):
            raise PermissionError("run_grant_expired")
        proof = authority_proof(proof, grant, revoked=revoked)
        return {
            "scope": scope.model_dump(mode="json"),
            "authorization_epoch": digest(proof),
            # Per-call scope check at send (``verify_authority``).
            "grant": grant_scope(grant),
        }

    async def authorize_principal(self, scope, principal, *, lock=False):
        from app.infrastructure.repositories.db_evaluation_dataset_repository import (
            DBEvaluationDatasetRepository,
        )

        if lock:
            await self.session.execute(
                text("SELECT id FROM users WHERE id=:id FOR SHARE"), {"id": principal.user_id}
            )
            if scope.team_id:
                await self.session.execute(
                    text(
                        "SELECT user_id FROM team_members WHERE team_id=:team AND user_id=:user FOR SHARE"
                    ),
                    {"team": scope.team_id, "user": principal.user_id},
                )
        await DBEvaluationDatasetRepository(self.session).authorize(scope, principal, write=True)

    async def authorize_tool(self, scope, *, skill_id, name, pack, connector_ids, lock=False):
        from app.domain.services.tools.tool_names import is_tool_allowed

        if skill_id is None:
            return
        from app.application.execution.loaded_skills import is_kernel_tool

        exempt = is_kernel_tool(name, pack)
        row = (
            (
                await self.session.execute(
                    text(
                        "SELECT enabled,allowed_tools,mcp_server_refs,a2a_server_refs FROM skills WHERE id=:id "
                        "AND (visibility='global' OR (CAST(:team AS text) IS NOT NULL AND team_id=:team) "
                        "OR (CAST(:team AS text) IS NULL AND owner_user_id=:owner AND team_id IS NULL))"
                        + (" FOR SHARE" if lock else "")
                    ),
                    {**scope_params(scope), "id": skill_id},
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or not row["enabled"]
            or (
                # Kernel tools (plan, context paging, tool_search, skill_load)
                # are exempt from the skill's allow-list (P3-08/P3-11).
                not exempt
                and row["allowed_tools"] is not None
                and not is_tool_allowed(name, row["allowed_tools"])
            )
        ):
            raise PermissionError("tool_skill_authorization_changed")
        if pack in {"mcp", "a2a"} and not set(connector_ids).issubset(
            row[pack + "_server_refs"] or []
        ):
            raise PermissionError("tool_connector_authorization_changed")

    async def inherit_requester(self, scope, *, parent_run_id, run_id):
        """The delegated child's admission proof: its parent's requester (P3-07).

        Who the child acts for comes from the parent's Run principal (the
        P4-05 inheritance the child's own principal is issued from); the
        parent's signed admission proof supplies that requester's principal,
        which must still be authorised in the scope now.
        """
        from app.domain.models.scope import OwnerScope, Principal

        parent = await PostgresRunPrincipalStore(self.session).principal_for(
            UUID(str(parent_run_id))
        )
        if parent is None:
            raise PermissionError("PARENT_GRANT_REQUIRED")
        admitted = await self.session.scalar(
            text(
                "SELECT body FROM execution_configurations WHERE scope_key=:scope AND run_id=:run "
                "AND body->>'stage'='admission' ORDER BY created_at,id LIMIT 1"
            ),
            {**scope_params(scope), "run": parent_run_id},
        )
        if admitted is None or "physical_requester" not in admitted:
            raise PermissionError("parent_requester_proof_required")
        requester = DBPhysicalRequesterRepository(self.session, signing_secret=self.signing_secret)
        try:
            sealed = requester.inherit(
                admitted["physical_requester"],
                scope=scope,
                parent_run_id=parent_run_id,
                run_id=run_id,
                requester_user_id=parent.requester_user_id,
            )
        except (ValueError, TypeError, KeyError) as error:
            raise PermissionError("parent_requester_proof_invalid") from error
        if sealed["proof"]["kind"] == "user":
            principal = Principal.model_validate(sealed["proof"]["principal"])
            await self.authorize_principal(
                OwnerScope.team(principal.user_id, scope.team_id)
                if scope.team_id
                else OwnerScope.personal(principal.user_id),
                principal,
                lock=True,
            )
        return sealed

    async def capture_requester(self, scope, authorization, *, run_id):
        from app.infrastructure.repositories.db_physical_requester_repository import (
            DBPhysicalRequesterRepository,
        )

        return await DBPhysicalRequesterRepository(
            self.session, signing_secret=self.signing_secret
        ).capture(scope, authorization, run_id=run_id)

    async def snapshot(self, scope, run_id, body, purpose):
        if purpose not in {"production", "evaluation_subject", "evaluation_judge", "unknown"}:
            raise ValueError("invalid usage purpose")
        identity = content_revision({"run_id": str(run_id), "purpose": purpose, "body": body})
        p = {
            **scope_params(scope),
            "id": identity,
            "run": run_id,
            "body": encoded(body),
            "purpose": purpose,
        }
        await self.session.execute(
            text("""INSERT INTO execution_configurations(id,run_id,body,purpose,owner_user_id,team_id,created_by)
        VALUES (:id,:run,CAST(:body AS jsonb),:purpose,:owner,:team,'execution-usage') ON CONFLICT DO NOTHING"""),
            p,
        )
        row = (
            (
                await self.session.execute(
                    text(
                        "SELECT * FROM execution_configurations WHERE scope_key=:scope AND id=:id"
                    ),
                    p,
                )
            )
            .mappings()
            .one()
        )
        if row["body"] != body or str(row["run_id"]) != str(run_id) or row["purpose"] != purpose:
            raise ValueError("configuration identity conflict")
        return identity

    async def admission_snapshot(self, scope, run_id, body, purpose):
        p = {**scope_params(scope), "run": run_id, "purpose": purpose}
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": p["scope"] + ":usage-admission:" + str(run_id)},
        )
        existing = await self.session.scalar(
            text(
                "SELECT id FROM execution_configurations WHERE scope_key=:scope AND run_id=:run AND body->>'stage'='admission' ORDER BY created_at,id LIMIT 1"
            ),
            p,
        )
        if existing is not None:
            return existing
        return await self.snapshot(scope, run_id, body, purpose)

    async def load_snapshot(self, scope, run_id, identity, purpose):
        body = await self.session.scalar(
            text(
                "SELECT body FROM execution_configurations WHERE scope_key=:scope AND run_id=:run AND id=:id AND purpose=:purpose"
            ),
            {**scope_params(scope), "run": run_id, "id": identity, "purpose": purpose},
        )
        if body is None:
            raise ValueError("admitted configuration unavailable")
        return body

    async def allocate(
        self,
        scope,
        *,
        run_id,
        activity_id,
        generation,
        claim_generation,
        configuration_id,
        request_snapshot,
        logical_group="invoke:0",
        activity_type=activity_types.MODEL_CALL,
        replayed=False,
    ):
        if activity_type not in {
            activity_types.MODEL_CALL,
            activity_types.TOOL_CALL,
            activity_types.RETRIEVAL_SEARCH,
            activity_types.KNOWLEDGE_BUILD,
            activity_types.CONTEXT_COMPACT,
        }:
            raise ValueError("physical dispatch activity unsupported")
        attempt = attempt_key(str(activity_id), generation, claim_generation)
        p = {
            **scope_params(scope),
            "run": run_id,
            "activity": activity_id,
            "activity_type": activity_type,
            "generation": generation,
            "claim": claim_generation,
            "attempt": attempt,
            "group": logical_group,
            "configuration": configuration_id,
            "request": encoded(request_snapshot),
            "replayed": replayed is True,
        }
        # Claim row first, then logical allocation lock. Each call is a NEW permit,
        # never a reuse of a successfully authorized send. No SQL lock crosses HTTP.
        valid = await self.session.scalar(
            text("""SELECT 1 FROM execution_activity_tasks WHERE activity_id=:activity
        AND aggregate_id=CAST(CAST(:run AS uuid) AS text) AND request_generation=:generation AND claim_generation=:claim
        AND activity_type=:activity_type AND status='call_started'
        AND owner_user_id IS NOT DISTINCT FROM :owner AND team_id IS NOT DISTINCT FROM :team FOR SHARE"""),
            p,
        )
        if not valid:
            raise ValueError("physical dispatch claim unavailable")
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": p["scope"] + ":dispatch:" + attempt + ":" + logical_group},
        )
        # The claim and allocation locks may block beyond either deadline. Use
        # wall-clock time only after both locks are held, before issuing a permit.
        valid = await self.session.scalar(
            text("""SELECT 1 FROM execution_activity_tasks WHERE activity_id=:activity
        AND claim_deadline>clock_timestamp() AND timeout_at>clock_timestamp()"""),
            p,
        )
        if not valid:
            raise ValueError("physical dispatch claim unavailable")
        ordinal = await self.session.scalar(
            text(
                "SELECT coalesce(max(ordinal),0)+1 FROM execution_model_dispatches WHERE scope_key=:scope AND attempt_id=:attempt AND logical_group=:group"
            ),
            p,
        )
        identity = str(uuid5(UUID(attempt), logical_group + ":" + str(ordinal)))
        await self.session.execute(
            text("""INSERT INTO execution_model_dispatches(call_identity,run_id,activity_id,generation,claim_generation,attempt_id,logical_group,ordinal,configuration_id,request_snapshot,replayed,owner_user_id,team_id,created_by)
        VALUES (:identity,:run,:activity,:generation,:claim,:attempt,:group,:ordinal,:configuration,CAST(:request AS jsonb),:replayed,:owner,:team,'execution-usage')"""),
            {**p, "identity": identity, "ordinal": ordinal},
        )
        return identity

    async def record(self, scope, identity, fact):
        if fact.get("call_identity") != identity or not isinstance(fact.get("usage"), dict):
            raise ValueError("invalid usage identity")
        for name, value in fact["usage"].items():
            if (
                name.endswith("_tokens")
                and value is not None
                and (type(value) is not int or not 0 <= value <= 9223372036854775807)
            ):
                raise ValueError("invalid usage count")
        latency = fact["usage"].get("latency")
        if latency is not None and (
            not isinstance(latency, dict)
            or set(latency) - _LATENCY_KEYS
            or any(
                value is not None
                and (type(value) is not int or not 0 <= value <= 9223372036854775807)
                for value in latency.values()
            )
        ):
            raise ValueError("invalid usage latency")
        evidence = (
            (
                await self.session.execute(
                    text(
                        "SELECT d.configuration_id,d.replayed,c.body FROM execution_model_dispatches d JOIN execution_configurations c ON c.id=d.configuration_id AND c.scope_key=d.scope_key WHERE d.scope_key=:scope AND d.call_identity=:identity"
                    ),
                    {**scope_params(scope), "identity": identity},
                )
            )
            .mappings()
            .one_or_none()
        )
        if evidence is None:
            raise ValueError("invalid usage dispatch")
        if (
            fact.get("configuration_id", evidence["configuration_id"])
            != evidence["configuration_id"]
        ):
            raise ValueError("usage configuration mismatch")
        # Only a replayed dispatch settles as replayed; replay charges nothing.
        if (fact.get("replayed") is True) != evidence["replayed"]:
            raise ValueError("usage replay mismatch")
        if evidence["replayed"]:
            if fact.get("cost_usd") != "0":
                raise ValueError("usage price snapshot mismatch")
        elif "price" in evidence["body"]:
            from app.domain.models.execution_usage import PriceSnapshot

            price = PriceSnapshot.model_validate(evidence["body"]["price"])
            cost = price.cost(fact["usage"])
            expected_cost = str(cost) if cost is not None else None
            if (
                fact.get("price_revision") != price.revision
                or fact.get("cost_usd") != expected_cost
            ):
                raise ValueError("usage price snapshot mismatch")
        p = {
            **scope_params(scope),
            "identity": identity,
            "fact": encoded(fact),
            "replayed": evidence["replayed"],
        }
        await self.session.execute(
            text("""INSERT INTO execution_model_settlements(call_identity,fact,replayed,owner_user_id,team_id,created_by)
        VALUES (:identity,CAST(:fact AS jsonb),:replayed,:owner,:team,'execution-usage') ON CONFLICT DO NOTHING"""),
            p,
        )
        row = await self.session.scalar(
            text(
                "SELECT fact FROM execution_model_settlements WHERE scope_key=:scope AND call_identity=:identity"
            ),
            p,
        )
        if row != fact:
            raise ValueError("conflicting physical usage callback")
        return row
