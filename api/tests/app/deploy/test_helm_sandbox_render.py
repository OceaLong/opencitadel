"""Helm / Compose passthrough of the sandbox runtime settings (P4-A19, P4-A20).

Only configuration rendering is verified here. Starting a real gVisor/Kata Pod
and a sandboxed Chromium inside it needs a Linux cluster and stays
``external_evidence_required``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
CHART = REPO_ROOT / "deploy/helm/opencitadel"
HELM = shutil.which("helm")
DOCKER = shutil.which("docker")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm is not installed (render not evidenced)")
needs_docker = pytest.mark.skipif(DOCKER is None, reason="docker is not installed")

RUNTIME_ENV = (
    "SANDBOX_RUNTIME_CLASS_NAME",
    "SANDBOX_RUNTIME_CLASS_USER_NAMESPACES",
    "SANDBOX_CHROMIUM_SANDBOX",
)


def _helm(*args: str, values: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    path = tmp_path / "values.json"
    path.write_text(json.dumps({"publicUrl": "https://citadel.example.test", **values}))
    return subprocess.run(
        [HELM, *args, str(CHART), "--namespace", "team-citadel", "--values", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


def _render(tmp_path: Path, values: dict) -> list[dict]:
    completed = _helm("template", "citadel", values=values, tmp_path=tmp_path)
    assert completed.returncode == 0, completed.stderr
    return [document for document in yaml.safe_load_all(completed.stdout) if document]


def _deployment(documents, name):
    return next(
        document
        for document in documents
        if document["kind"] == "Deployment" and document["metadata"]["name"] == name
    )


def _env(container) -> dict:
    return {entry["name"]: entry.get("value") for entry in container.get("env", [])}


def _runtime_envs(documents) -> dict[str, dict]:
    api = _deployment(documents, "citadel-api")["spec"]["template"]["spec"]
    kernel = _deployment(documents, "citadel-execution-kernel")["spec"]["template"]["spec"]
    containers = {
        "migrate": next(c for c in api["initContainers"] if c["name"] == "migrate"),
        "api": api["containers"][0],
        "execution-kernel": kernel["containers"][0],
    }
    return {
        name: {key: _env(container).get(key) for key in RUNTIME_ENV}
        for name, container in containers.items()
    }


def _runtime_class_rbac(documents):
    return [
        document
        for document in documents
        if document["kind"] in {"ClusterRole", "ClusterRoleBinding"}
        and document["metadata"]["name"].endswith("-runtimeclass-reader")
    ]


@needs_helm
def test_helm_render_gvisor_sets_pod_runtime_class_and_lint_passes(tmp_path) -> None:
    values = {"sandbox": {"runtimeClassName": "gvisor"}}
    lint = _helm("lint", values=values, tmp_path=tmp_path)
    assert lint.returncode == 0, lint.stdout + lint.stderr

    documents = _render(tmp_path, values)
    # Seed default reaches the migration seed, the API and the Pod-creating kernel.
    for env in _runtime_envs(documents).values():
        assert env == {
            "SANDBOX_RUNTIME_CLASS_NAME": "gvisor",
            "SANDBOX_RUNTIME_CLASS_USER_NAMESPACES": "false",
            "SANDBOX_CHROMIUM_SANDBOX": "auto",
        }

    rbac = {document["kind"]: document for document in _runtime_class_rbac(documents)}
    assert rbac["ClusterRole"]["rules"] == [
        {
            "apiGroups": ["node.k8s.io"],
            "resources": ["runtimeclasses"],
            "resourceNames": ["gvisor"],
            "verbs": ["get"],
        }
    ]
    binding = rbac["ClusterRoleBinding"]
    assert binding["roleRef"]["name"] == rbac["ClusterRole"]["metadata"]["name"]
    assert binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "citadel-execution-kernel",
            "namespace": "team-citadel",
        }
    ]


@needs_helm
def test_helm_defaults_leave_existing_deployments_unchanged(tmp_path) -> None:
    documents = _render(tmp_path, {})
    for env in _runtime_envs(documents).values():
        assert env == {
            "SANDBOX_RUNTIME_CLASS_NAME": "",
            "SANDBOX_RUNTIME_CLASS_USER_NAMESPACES": "false",
            "SANDBOX_CHROMIUM_SANDBOX": "auto",
        }
    # No cluster-scoped object unless a runtime class is requested.
    assert _runtime_class_rbac(documents) == []
    assert not [d for d in documents if d["kind"] in {"ClusterRole", "ClusterRoleBinding"}]


@needs_helm
def test_helm_passes_userns_and_chromium_mode(tmp_path) -> None:
    documents = _render(
        tmp_path,
        {
            "sandbox": {
                "runtimeClassName": "kata",
                "runtimeClassUserNamespaces": True,
                "chromiumSandbox": "enabled",
            }
        },
    )
    for env in _runtime_envs(documents).values():
        assert env == {
            "SANDBOX_RUNTIME_CLASS_NAME": "kata",
            "SANDBOX_RUNTIME_CLASS_USER_NAMESPACES": "true",
            "SANDBOX_CHROMIUM_SANDBOX": "enabled",
        }


@needs_helm
def test_helm_runtime_class_without_rbac_create_renders_no_cluster_role(tmp_path) -> None:
    documents = _render(
        tmp_path, {"rbac": {"create": False}, "sandbox": {"runtimeClassName": "gvisor"}}
    )
    assert _runtime_class_rbac(documents) == []


@needs_helm
@pytest.mark.parametrize(
    "sandbox",
    [
        {"runtimeClassName": "gVisor"},
        {"runtimeClassName": "-gvisor"},
        {"runtimeClassName": "a" * 254},
        {"chromiumSandbox": "on"},
        {"runtimeClassUserNamespaces": "yes"},
        {"unknown": 1},
    ],
)
def test_helm_schema_rejects_invalid_sandbox_values(tmp_path, sandbox) -> None:
    completed = _helm("template", "citadel", values={"sandbox": sandbox}, tmp_path=tmp_path)
    assert completed.returncode != 0
    assert "sandbox" in completed.stderr


# --- Compose -----------------------------------------------------------------

_COMPOSE_INPUTS = {
    "COMPOSE_PROJECT_NAME": "opencitadel-runtime-contract",
    "COMPOSE_PROFILES": "local,fixed-sandbox",
    "FRONTEND_BASE_URL": "http://localhost:9088",
    "NGINX_PORT": "9088",
    "POSTGRES_ADMIN_PASSWORD": "admin-password-for-config-contract",
    "POSTGRES_MIGRATION_PASSWORD": "migration-password-for-config-contract",
    "POSTGRES_PASSWORD": "application-password-for-config-contract",
    "POSTGRES_KERNEL_PASSWORD": "kernel-password-for-config-contract",
    "API_KEY_SECRET": "api-key-secret-for-config-contract-32",
    "AUDIT_SIGNING_KEY": "audit-secret-for-config-contract-32",
    "JWT_SECRET": "jwt-secret-for-config-contract-32",
    "SESSION_SECRET": "session-secret-for-config-contract-32",
    "SANDBOX_BROKER_TOKEN": "broker-token-for-config-contract-32",
    "SANDBOX_TOKEN_SEED": "sandbox-seed-for-config-contract-32",
    "REDIS_PASSWORD": "redis-password-for-config-contract",
    "MINIO_SECRET_KEY": "minio-password-for-config-contract",
}


def _compose(tmp_path: Path, *args: str, **overrides: str) -> subprocess.CompletedProcess:
    env_file = tmp_path / "installation.env"
    inputs = {**_COMPOSE_INPUTS, "OPENCITADEL_ENV_FILE": str(env_file), **overrides}
    env_file.write_text("\n".join(f"{key}={value}" for key, value in inputs.items()) + "\n")
    return subprocess.run(
        [DOCKER, "compose", "--env-file", str(env_file), "config", *args],
        cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )


def _compose_services(tmp_path: Path, **overrides: str) -> dict:
    completed = _compose(tmp_path, "--format", "json", **overrides)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)["services"]


@needs_docker
def test_compose_config_passes_with_sandbox_runtime_variable(tmp_path) -> None:
    quiet = _compose(tmp_path, "--quiet", SANDBOX_RUNTIME="runsc")
    assert quiet.returncode == 0, quiet.stderr

    services = _compose_services(tmp_path, SANDBOX_RUNTIME="runsc")
    assert services["opencitadel-sandbox"]["runtime"] == "runsc"
    # The dynamic-sandbox driver (broker, and api/kernel settings) sees the same runtime.
    for name in (
        "opencitadel-sandbox-broker",
        "opencitadel-api",
        "opencitadel-execution-kernel",
    ):
        assert services[name]["environment"]["SANDBOX_RUNTIME"] == "runsc"


@needs_docker
def test_compose_default_runtime_is_unchanged(tmp_path) -> None:
    services = _compose_services(tmp_path)
    assert services["opencitadel-sandbox"]["runtime"] == "runc"
    # Empty = the Docker daemon's default runtime for dynamic sandboxes.
    assert services["opencitadel-sandbox-broker"]["environment"]["SANDBOX_RUNTIME"] == ""
