"""Helm / Compose rendering of the mcp-runner deployment (P4-A22, configuration only).

Starting runner Pods under gVisor/Kata needs a Linux cluster and stays
``external_evidence_required``; the runner process itself is exercised by
``mcp-runner/tests`` and the kernel side by ``test_mcp_client_stdio_mode``.
"""

from __future__ import annotations

import json

import pytest

from tests.app.deploy.test_helm_sandbox_render import (
    _compose,
    _compose_services,
    _deployment,
    _env,
    _helm,
    _render,
    needs_docker,
    needs_helm,
)

RUNNER_ENV = (
    "MCP_RUNNER_IMAGE",
    "MCP_RUNNER_RUNTIME_CLASS_NAME",
    "MCP_RUNNER_MEMORY_LIMIT",
    "MCP_RUNNER_CPU_LIMIT",
    "MCP_RUNNER_PIDS_LIMIT",
    "MCP_RUNNER_IDLE_SECONDS",
    "MCP_STDIO_IN_PROCESS",
)


def _kernel_env(documents) -> dict:
    kernel = _deployment(documents, "citadel-execution-kernel")["spec"]["template"]["spec"]
    return _env(kernel["containers"][0])


def _named(documents, kind, name):
    return next((d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name), None)


@needs_helm
def test_helm_default_renders_runner_env_rbac_and_network_policy(tmp_path) -> None:
    lint = _helm("lint", values={}, tmp_path=tmp_path)
    assert lint.returncode == 0, lint.stdout + lint.stderr
    documents = _render(tmp_path, {})
    env = _kernel_env(documents)
    assert env["MCP_RUNNER_IMAGE"].startswith("ghcr.io/ocealong/opencitadel-mcp-runner:")
    assert env["MCP_STDIO_IN_PROCESS"] == "false"
    assert env["MCP_RUNNER_RUNTIME_CLASS_NAME"] == ""
    assert env["MCP_RUNNER_IDLE_SECONDS"] == "600"
    assert env["MCP_RUNNER_MAX_SESSIONS"] == "4"
    assert env["MCP_RUNNER_MAX_LIFETIME_SECONDS"] == "86400"
    assert env["MCP_RUNNER_MAX_RUNNERS"] == "32"

    role = _named(documents, "Role", "citadel-execution-kernel-mcp-runner")
    # Create only: the kernel can neither read nor delete Secrets.
    assert role["rules"] == [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["create"]}]
    binding = _named(documents, "RoleBinding", "citadel-execution-kernel-mcp-runner")
    assert binding["subjects"][0]["name"] == "citadel-execution-kernel"

    policy = _named(documents, "NetworkPolicy", "citadel-mcp-runner")
    assert policy["spec"]["podSelector"] == {"matchLabels": {"opencitadel.io/mcp-runner": "true"}}
    (ingress,) = policy["spec"]["ingress"]
    assert ingress["ports"] == [{"protocol": "TCP", "port": 8090}]
    assert (
        ingress["from"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        == "execution-kernel"
    )
    egress = policy["spec"]["egress"]
    assert [rule["ports"][0]["port"] for rule in egress] == [53, 3128]
    assert (
        egress[1]["to"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        == "egress-proxy"
    )
    assert not any("ipBlock" in str(rule) for rule in egress)

    proxy = _named(documents, "NetworkPolicy", "citadel-egress-proxy")
    if proxy is not None:
        sources = [
            peer["podSelector"]["matchLabels"] for peer in proxy["spec"]["ingress"][0]["from"]
        ]
        assert {"opencitadel.io/mcp-runner": "true"} in sources
    kernel_policy = _named(documents, "NetworkPolicy", "citadel-execution-kernel")
    assert any(
        rule.get("to", [{}])[0].get("podSelector", {}).get("matchLabels")
        == {"opencitadel.io/mcp-runner": "true"}
        for rule in kernel_policy["spec"]["egress"]
    )


@needs_helm
def test_helm_runtime_class_and_resources_pass_through(tmp_path) -> None:
    documents = _render(
        tmp_path,
        {
            "mcpRunner": {
                "runtimeClassName": "gvisor",
                "image": "registry.example/runner:1",
                "memoryLimit": "1g",
                "cpuLimit": 1,
                "idleSeconds": 120,
            }
        },
    )
    env = _kernel_env(documents)
    assert env["MCP_RUNNER_RUNTIME_CLASS_NAME"] == "gvisor"
    assert env["MCP_RUNNER_IMAGE"] == "registry.example/runner:1"
    assert env["MCP_RUNNER_MEMORY_LIMIT"] == "1g"
    assert env["MCP_RUNNER_CPU_LIMIT"] == "1"
    assert env["MCP_RUNNER_IDLE_SECONDS"] == "120"


@needs_helm
def test_helm_disabled_runner_renders_no_image_role_or_policy(tmp_path) -> None:
    documents = _render(tmp_path, {"mcpRunner": {"enabled": False}})
    env = _kernel_env(documents)
    # No image -> stdio integrations fail MCP_RUNNER_NOT_CONFIGURED (not in-process).
    assert env["MCP_RUNNER_IMAGE"] == ""
    assert env["MCP_STDIO_IN_PROCESS"] == "false"
    assert _named(documents, "Role", "citadel-execution-kernel-mcp-runner") is None
    assert _named(documents, "NetworkPolicy", "citadel-mcp-runner") is None


@needs_helm
@pytest.mark.parametrize(
    "values",
    [
        {"mcpRunner": {"runtimeClassName": "Bad Name"}},
        {"mcpRunner": {"memoryLimit": "lots"}},
        {"mcpRunner": {"unknown": True}},
    ],
)
def test_helm_schema_rejects_invalid_runner_values(tmp_path, values) -> None:
    completed = _helm("template", "citadel", values=values, tmp_path=tmp_path)
    assert completed.returncode != 0


@needs_docker
def test_compose_builds_runner_image_on_its_own_internal_network(tmp_path) -> None:
    quiet = _compose(tmp_path, "--quiet")
    assert quiet.returncode == 0, quiet.stderr
    services = _compose_services(tmp_path)
    for name in ("opencitadel-sandbox-broker", "opencitadel-api", "opencitadel-execution-kernel"):
        environment = services[name]["environment"]
        assert environment["MCP_RUNNER_IMAGE"] == "opencitadel-mcp-runner"
        assert environment["MCP_STDIO_IN_PROCESS"] == "false"
        assert environment["MCP_RUNNER_NETWORK"].endswith("_opencitadel-mcp-runner-network")
    assert "opencitadel-mcp-runner-network" in services["opencitadel-execution-kernel"]["networks"]
    assert "opencitadel-mcp-runner-network" in services["opencitadel-sandbox-egress"]["networks"]
    assert "opencitadel-mcp-runner-network" not in services["opencitadel-api"]["networks"]
    full = _compose(tmp_path, "--format", "json", COMPOSE_PROFILES="mcp-runner-image")
    assert full.returncode == 0, full.stderr
    config = json.loads(full.stdout)
    runner = config["services"]["opencitadel-mcp-runner"]
    assert runner["image"] == "opencitadel-mcp-runner"
    assert runner["build"]["context"].endswith("mcp-runner")
    assert runner["read_only"] is True
    assert runner["cap_drop"] == ["ALL"]
    assert config["networks"]["opencitadel-mcp-runner-network"]["internal"] is True


@needs_docker
def test_compose_dev_mode_flag_passes_through(tmp_path) -> None:
    services = _compose_services(tmp_path, MCP_STDIO_IN_PROCESS="true")
    assert services["opencitadel-execution-kernel"]["environment"]["MCP_STDIO_IN_PROCESS"] == "true"
