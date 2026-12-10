"""Read-only ``plan_operation`` (P4-04): the patch an action would apply, never applied."""

import asyncio

import pytest
from opencitadel_ops_actuator.capabilities import capability_manifest
from opencitadel_ops_actuator.server import create_server


def _writes(fake_k8s) -> int:
    return fake_k8s.patch_attempts + fake_k8s.restart_calls + fake_k8s.scale_calls


@pytest.mark.asyncio
async def test_plan_operation_is_read_only_and_returns_digest_without_writes(
    make_actuator, fake_k8s
):
    actuator = make_actuator()

    plan = await actuator.plan_operation(
        "scale_workload", "demo", "api", "deployment", {"replicas": 5}
    )

    assert plan["schema_version"] == 2
    assert plan["error_code"] is None
    assert plan["action"] == "scale_workload"
    assert plan["target"]["uid"] == fake_k8s.uid
    assert plan["target"]["target_ref"] == actuator.settings.target_ref
    assert (
        plan["capability_hash"]
        == capability_manifest(actuator.settings.target_ref)["overall_capability_hash"]
    )
    assert plan["before_snapshot"]["replicas"] == 3
    assert plan["planned_patch"] == {"spec": {"replicas": 5}}
    assert "3 -> 5" in plan["impact_summary"]
    assert len(plan["plan_digest"]) == 64
    # No workload patch and no journal entry: the plan touched nothing.
    assert _writes(fake_k8s) == 0
    assert fake_k8s.core.items == {}


@pytest.mark.asyncio
async def test_plan_digest_is_stable_and_follows_the_baseline(make_actuator, fake_k8s):
    actuator = make_actuator()
    first = await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {})
    again = await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {})
    assert first["plan_digest"] == again["plan_digest"]

    # Status-only churn (resourceVersion) is not drift ...
    fake_k8s.resource_version += 1
    churn = await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {})
    assert churn["plan_digest"] == first["plan_digest"]
    # ... a spec change (generation) or a recreated workload (UID) is.
    fake_k8s.generation += 1
    assert (await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {}))[
        "plan_digest"
    ] != first["plan_digest"]
    fake_k8s.uid = "uid-api-2"
    assert (await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {}))[
        "target"
    ]["uid"] == "uid-api-2"


@pytest.mark.asyncio
async def test_rollback_plan_shows_previous_template_and_changes_with_revisions(
    make_actuator, fake_k8s
):
    actuator = make_actuator()
    plan = await actuator.plan_operation("rollback_workload", "demo", "api", "deployment", {})

    assert plan["planned_patch"]["spec"]["template"] == {
        "version": "template-v1",
        "$patch": "replace",
    }
    assert "revision 1" in plan["impact_summary"]
    fake_k8s.revisions = ["template-v1", "template-v2", "template-v3"]
    newer = await actuator.plan_operation("rollback_workload", "demo", "api", "deployment", {})
    assert newer["plan_digest"] != plan["plan_digest"]
    assert _writes(fake_k8s) == 0
    assert fake_k8s.rollback_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "namespace", "workload", "kind", "parameters", "code"),
    [
        ("scale_workload", "demo", "api", "deployment", {"replicas": 99}, "REPLICAS_OUT_OF_BOUNDS"),
        ("restart_workload", "other", "api", "deployment", {}, "NAMESPACE_DENIED"),
        ("rollback_workload", "demo", "cache", "statefulset", {}, "KIND_MISMATCH"),
        ("restart_workload", "demo", "api", "deployment", {"replicas": 2}, "OPERATION_CONFLICT"),
        ("delete_workload", "demo", "api", "deployment", {}, "OPERATION_CONFLICT"),
    ],
)
async def test_plan_rejects_what_the_action_would_reject(
    make_actuator, fake_k8s, action, namespace, workload, kind, parameters, code
):
    plan = await make_actuator().plan_operation(action, namespace, workload, kind, parameters)
    assert plan["error_code"] == code
    assert plan["plan_digest"] is None
    assert _writes(fake_k8s) == 0


@pytest.mark.asyncio
async def test_rollback_plan_without_a_previous_revision_is_an_error(make_actuator, fake_k8s):
    fake_k8s.revisions = ["template-v1"]
    plan = await make_actuator().plan_operation(
        "rollback_workload", "demo", "api", "deployment", {}
    )
    assert plan["error_code"] == "NO_ROLLBACK_REVISION"


@pytest.mark.asyncio
async def test_rollback_plan_never_reveals_literal_env_values(make_actuator, fake_k8s):
    secret = {"containers": [{"name": "api", "env": [{"name": "DB", "value": "hunter2"}]}]}
    fake_k8s.revisions = [secret, "template-v2"]
    plan = await make_actuator().plan_operation(
        "rollback_workload", "demo", "api", "deployment", {}
    )
    assert plan["error_code"] == "OPERATION_JOURNAL_SENSITIVE"
    assert "hunter2" not in str(plan)


def test_plan_operation_is_registered_read_only_with_manifest_hashes():
    tools = {item.name: item for item in asyncio.run(create_server().list_tools())}
    assert tools["plan_operation"].annotations.readOnlyHint is True
    assert tools["plan_operation"].annotations.destructiveHint is False
    assert {"action", "namespace", "workload", "kind"} <= set(
        tools["plan_operation"].inputSchema["required"]
    )
    manifest = capability_manifest("demo")
    assert "plan_operation" in manifest["enabled_tools"]
    assert manifest["input_schema_hashes"]["plan_operation"]
    assert (
        manifest["output_schema_hashes"]["plan_operation"]
        != (manifest["output_schema_hashes"]["restart_workload"])
    )
    assert manifest["effect_contract"]["plan"] == "plan_operation"


SPEC_EDITS = [
    ("image", {"containers": [{"name": "api", "image": "api:v3"}]}),
    ("env", {"containers": [{"name": "api", "image": "api:v2", "env": [{"name": "MODE"}]}]}),
    ("command", {"containers": [{"name": "api", "image": "api:v2", "command": ["run"]}]}),
    (
        "resources",
        {"containers": [{"name": "api", "image": "api:v2", "resources": {"limits": {"cpu": "2"}}}]},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["restart_workload", "scale_workload", "rollback_workload"])
@pytest.mark.parametrize(("field", "template"), SPEC_EDITS)
async def test_spec_edits_of_the_live_template_change_the_plan_digest(
    make_actuator, fake_k8s, action, field, template
):
    """Image/env/command/resources edits are drift even if generation were not bumped."""
    parameters = {"replicas": 5} if action == "scale_workload" else {}
    fake_k8s.current_template = {"containers": [{"name": "api", "image": "api:v2"}]}
    actuator = make_actuator()
    first = await actuator.plan_operation(action, "demo", "api", "deployment", parameters)
    # Status churn: not drift.
    fake_k8s.resource_version += 5
    churn = await actuator.plan_operation(action, "demo", "api", "deployment", parameters)
    assert churn["plan_digest"] == first["plan_digest"]

    fake_k8s.current_template = template
    edited = await actuator.plan_operation(action, "demo", "api", "deployment", parameters)
    assert edited["plan_digest"] != first["plan_digest"], field
    # Only a hash of the live template is shown, never its literals.
    assert "api:v3" not in str(edited["before_snapshot"])


@pytest.mark.asyncio
async def test_desired_replicas_change_the_plan_digest(make_actuator, fake_k8s):
    actuator = make_actuator()
    first = await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {})
    fake_k8s.replicas = 4
    assert (await actuator.plan_operation("restart_workload", "demo", "api", "deployment", {}))[
        "plan_digest"
    ] != first["plan_digest"]
    target_two = await actuator.plan_operation(
        "scale_workload", "demo", "api", "deployment", {"replicas": 2}
    )
    target_three = await actuator.plan_operation(
        "scale_workload", "demo", "api", "deployment", {"replicas": 3}
    )
    assert target_two["plan_digest"] != target_three["plan_digest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "template"), SPEC_EDITS)
async def test_rollback_target_template_edits_change_the_plan_digest(
    make_actuator, fake_k8s, field, template
):
    fake_k8s.revisions = [{"containers": [{"name": "api", "image": "api:v1"}]}, "template-v2"]
    actuator = make_actuator()
    first = await actuator.plan_operation("rollback_workload", "demo", "api", "deployment", {})
    fake_k8s.revisions = [template, "template-v2"]
    edited = await actuator.plan_operation("rollback_workload", "demo", "api", "deployment", {})
    if edited["error_code"] is None:
        assert edited["plan_digest"] != first["plan_digest"], field
    else:  # literal command: refused, never a matching digest
        assert edited["error_code"] == "OPERATION_JOURNAL_SENSITIVE"
