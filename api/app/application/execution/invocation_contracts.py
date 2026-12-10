"""Persist the selected existing contract and bind an exact, canonical intent."""

from collections.abc import Mapping
from uuid import UUID, uuid5

from app.application.execution.policy_evaluation import unavailable_decision
from app.domain.evaluation.configuration import digest
from app.domain.evaluation.errors import ReplayMismatch
from app.domain.execution.principal import grant_permits
from app.domain.execution.tool_contract import (
    RecordedContract,
    ToolApprovalSubject,
    ToolContractChanged,
)
from app.domain.services.tools.credential_patterns import redact_text


def finalize_subject(subject: ToolApprovalSubject, arguments: dict) -> ToolApprovalSubject:
    arguments_digest = digest(arguments)
    identity = digest(
        {
            "tool_call_id": subject.tool_call_id,
            "tool_name": subject.tool_name,
            "contract_digest": subject.contract_digest,
            "arguments_digest": arguments_digest,
            "scope_digest": subject.scope_digest,
            "authorization_epoch": subject.authorization_epoch,
        }
    )
    return subject.model_copy(
        update={
            "invocation_id": uuid5(subject.originating_activity_id, f"invocation:v1:{identity}"),
            "arguments_digest": arguments_digest,
            "target_digest": digest({"rule": "all_arguments_v1", "arguments": arguments}),
        }
    )


async def freeze_calls(objects, request, snapshot, calls):
    by_name = {definition.name: definition for definition in snapshot.definitions}
    for call in calls:
        definition = by_name[call["name"]]
        contract = definition.contract
        if contract is None:
            # Replay/isolated authorities retain their existing exact binding.
            continue
        if not snapshot.authority:
            raise ToolContractChanged("authorization_missing")
        ref, object_digest = await objects.put_input(
            UUID(request.aggregate_id), contract.model_dump(mode="json")
        )
        subject = ToolApprovalSubject(
            invocation_id=uuid5(request.activity_id, call["call_id"]),
            originating_activity_id=request.activity_id,
            tool_call_id=call["call_id"],
            tool_name=call["name"],
            contract_ref=ref,
            contract_object_digest=object_digest,
            contract_digest=contract.digest,
            arguments_digest=digest(call["arguments"]),
            target_digest=digest({"rule": "all_arguments_v1", "arguments": call["arguments"]}),
            scope_digest=digest(snapshot.authority["scope"]),
            authorization_epoch=snapshot.authority["authorization_epoch"],
        )
        final = finalize_subject(subject, call["arguments"])
        call["subject"] = final.model_dump(mode="json")
        # First of the two evaluations (the second runs at send time): the
        # frozen verdict routes the call by tier in the planner. A contract-
        # bound catalog without an evaluator fails closed (T3, no send).
        evaluate = getattr(snapshot, "policy", None)
        decision = (
            await evaluate(final, contract, call["arguments"])
            if evaluate is not None
            else unavailable_decision()
        )
        call["policy_decision"] = decision.model_dump(mode="json")
        call["pure_clarification"] = contract.is_pure_clarification
        # Only a native_safe contract may be re-run as an activity retry attempt.
        call["recovery_safe"] = contract.recovery_safe
        # Contract v3: the call's tool.preview dry run (omitted at "none").
        preview = (
            contract.effect_contract.preview_capability if contract.effect_contract else "none"
        )
        if preview != "none":
            call["preview_capability"] = preview
        if definition.approval_feedback_param:
            call["approval_feedback_param"] = definition.approval_feedback_param
        # Approval card: credential names the proxy would inject (omitted when none).
        scopes = credential_scope_entries(definition.credential_scopes)
        if scopes:
            call["credential_scopes"] = scopes
    return calls


def credential_scope_entries(scopes) -> list[dict[str, str]]:
    """``{integration_name, scope}`` entries with any credential-shaped text redacted."""
    entries = []
    for item in list(scopes or ())[:32]:
        if not isinstance(item, Mapping):
            continue
        name, scope = item.get("integration_name"), item.get("scope")
        if not (isinstance(name, str) and name and isinstance(scope, str) and scope):
            continue
        entries.append(
            {
                "integration_name": redact_text(name)[0][:128],
                "scope": redact_text(scope)[0][:256],
            }
        )
    return entries


async def load_contract(
    objects, subject: ToolApprovalSubject, *, call, request, bounded=False, read_limit=65536
):
    if not subject.contract_ref.startswith(f"execution/inputs/{request.aggregate_id}/"):
        raise ToolContractChanged("invocation_binding_invalid")
    load = objects.load_input_bounded if bounded else objects.load_input
    contract = RecordedContract.model_validate(
        await load(
            key=subject.contract_ref,
            expected_digest=subject.contract_object_digest,
            **({"limit": read_limit} if bounded else {}),
        )
    )
    final = finalize_subject(subject, call["arguments"])
    if (
        contract.contract_schema_version not in {2, 3}
        or contract.digest != subject.contract_digest
        or contract.name != call["name"]
        or contract.name != subject.tool_name
        or call["call_id"] != subject.tool_call_id
        or final != subject
    ):
        raise ToolContractChanged("invocation_binding_invalid")
    return contract


def contract_integrations(contract) -> tuple[str, ...]:
    """The grant integrations (``mcp:<id>`` / ``a2a:<id>``) a contract's call uses."""
    if contract.pack not in {"mcp", "a2a"}:
        return ()
    return tuple(f"{contract.pack}:{connector}" for connector in contract.connector_bindings)


async def verify_authority(uow, context, subject, contract, *, kb_versions=()):
    """Send-time authority: frozen scope and epoch, the Run's delegated grant
    (the tool, its integration and any knowledge-base version it reads must be
    inside the grant -- P4-05) and the contract's connector bindings."""
    try:
        authority = await uow.execution_usage.invocation_authority(
            context.run.owner_scope, context.run.run_id, lock=True
        )
        if (
            digest(authority["scope"]) != subject.scope_digest
            or authority["authorization_epoch"] != subject.authorization_epoch
        ):
            raise ToolContractChanged("authorization_changed")
        if not grant_permits(
            authority.get("grant"),
            tool_name=subject.tool_name,
            integrations=contract_integrations(contract),
            kb_versions=tuple(kb_versions),
        ):
            raise ToolContractChanged("authorization_changed")
        for connector_id, expected in contract.connector_bindings.items():
            current = await uow.evaluation_recording.connector_binding(
                context.run.owner_scope,
                contract.pack,
                connector_id,
                lock=True,
                execution=True,
                tool_name=contract.source_name,
            )
            if current != expected:
                raise ToolContractChanged("contract_changed")
        return authority
    except ReplayMismatch as error:
        raise ToolContractChanged("contract_changed") from error
    except PermissionError as error:
        raise ToolContractChanged("authorization_changed") from error
