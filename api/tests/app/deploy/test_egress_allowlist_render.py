"""Helm / Compose wiring of the deployment-global egress allowlist (P4-A21).

Rendering only; the live Compose check is ``scripts/tests/egress_allowlist_check.sh``.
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
ALLOWLIST_CM = "citadel-egress-proxy-allowlist"


def _helm(tmp_path: Path, values: dict) -> subprocess.CompletedProcess:
    path = tmp_path / "values.json"
    path.write_text(json.dumps({"publicUrl": "https://citadel.example.test", **values}))
    return subprocess.run(
        [
            HELM,
            "template",
            "citadel",
            str(CHART),
            "--namespace",
            "team-citadel",
            "--values",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _render(tmp_path: Path, values: dict | None = None) -> list[dict]:
    completed = _helm(tmp_path, values or {})
    assert completed.returncode == 0, completed.stderr
    return [document for document in yaml.safe_load_all(completed.stdout) if document]


def _find(documents, kind: str, name: str) -> dict | None:
    return next(
        (d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name),
        None,
    )


def _pod(documents, name: str) -> dict:
    deployment = _find(documents, "Deployment", name)
    assert deployment is not None
    return deployment["spec"]["template"]["spec"]


def _env(container: dict) -> dict:
    return {entry["name"]: entry.get("value") for entry in container.get("env", [])}


@needs_helm
def test_default_render_seeds_denylist_and_mounts_the_include_directory(tmp_path) -> None:
    documents = _render(tmp_path)

    allowlist = _find(documents, "ConfigMap", ALLOWLIST_CM)
    assert allowlist is not None
    seed = allowlist["data"]["allowlist.conf"]
    assert seed.splitlines()[0] == "# opencitadel-egress-policy mode=denylist version=0"
    assert "http_access allow all" in seed

    proxy = _find(documents, "ConfigMap", "citadel-egress-proxy")
    assert proxy["data"]["squid.conf"] == (
        REPO_ROOT / "deploy/squid/squid.conf"
    ).read_text().rstrip("\n")
    assert proxy["data"]["entrypoint.sh"] == (
        (REPO_ROOT / "deploy/squid/entrypoint.sh").read_text().rstrip("\n")
    )

    pod = _pod(documents, "citadel-egress-proxy")
    [squid] = pod["containers"]
    assert squid["command"] == ["/bin/bash", "/opt/opencitadel/entrypoint.sh"]
    assert _env(squid) == {
        "EGRESS_CONF_DIR": "/etc/squid/opencitadel.d",
        "EGRESS_PROXY_MODE": "denylist",
        "EGRESS_CONF_POLL_SECONDS": "5",
    }
    mounts = {mount["mountPath"]: mount for mount in squid["volumeMounts"]}
    include = mounts["/etc/squid/opencitadel.d"]
    assert "subPath" not in include
    assert include["readOnly"] is True
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes[include["name"]]["configMap"]["name"] == ALLOWLIST_CM
    assert mounts["/opt/opencitadel/entrypoint.sh"]["subPath"] == "entrypoint.sh"


@needs_helm
def test_allowlist_mode_seed_denies_everything_until_the_api_publishes(tmp_path) -> None:
    documents = _render(tmp_path, {"egressProxy": {"mode": "allowlist"}})

    seed = _find(documents, "ConfigMap", ALLOWLIST_CM)["data"]["allowlist.conf"]
    [squid] = _pod(documents, "citadel-egress-proxy")["containers"]
    assert _env(squid)["EGRESS_PROXY_MODE"] == "allowlist"
    assert seed.splitlines()[0] == "# opencitadel-egress-policy mode=allowlist version=0"
    assert [line for line in seed.splitlines() if not line.startswith("#")] == [
        "http_access deny all"
    ]


@needs_helm
def test_invalid_mode_fails_rendering(tmp_path) -> None:
    completed = _helm(tmp_path, {"egressProxy": {"mode": "allow all"}})

    assert completed.returncode != 0
    assert "egressProxy.mode must be denylist or allowlist" in completed.stderr


@needs_helm
def test_api_may_update_only_the_allowlist_configmap(tmp_path) -> None:
    documents = _render(tmp_path)

    role = _find(documents, "Role", "citadel-api-egress-allowlist")
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "resourceNames": [ALLOWLIST_CM],
            "verbs": ["get", "update"],
        }
    ]
    binding = _find(documents, "RoleBinding", "citadel-api-egress-allowlist")
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "citadel-api", "namespace": "team-citadel"}
    ]
    assert binding["roleRef"]["name"] == "citadel-api-egress-allowlist"
    assert _find(documents, "ServiceAccount", "citadel-api") is not None

    pod = _pod(documents, "citadel-api")
    assert pod["serviceAccountName"] == "citadel-api"
    api = next(c for c in pod["containers"] if c["name"] == "api")
    env = _env(api)
    assert env["EGRESS_POLICY_PUBLISHER"] == "configmap"
    assert env["EGRESS_POLICY_CONFIGMAP_NAME"] == ALLOWLIST_CM
    assert env["EGRESS_POLICY_CONFIGMAP_NAMESPACE"] == "team-citadel"
    # Only the API publishes; other workloads get neither the env nor the account.
    kernel = _pod(documents, "citadel-execution-kernel")
    assert "EGRESS_POLICY_PUBLISHER" not in _env(kernel["containers"][0])
    migrate = next(c for c in pod.get("initContainers", []) if c["name"] == "migrate")
    assert "EGRESS_POLICY_PUBLISHER" not in _env(migrate)


@needs_helm
@pytest.mark.parametrize(
    "values",
    [
        {"egressProxy": {"allowlist": {"managedByApi": False}}},
        {"rbac": {"create": False}},
    ],
)
def test_unmanaged_allowlist_renders_no_api_rbac(tmp_path, values) -> None:
    documents = _render(tmp_path, values)

    assert _find(documents, "Role", "citadel-api-egress-allowlist") is None
    assert _find(documents, "ServiceAccount", "citadel-api") is None
    pod = _pod(documents, "citadel-api")
    assert "serviceAccountName" not in pod
    api = next(c for c in pod["containers"] if c["name"] == "api")
    assert "EGRESS_POLICY_PUBLISHER" not in _env(api)
    assert _find(documents, "ConfigMap", ALLOWLIST_CM) is not None


@needs_helm
def test_values_drop_the_unused_allowed_domains_key() -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text())

    assert "allowedDomains" not in values["egressProxy"]
    assert values["egressProxy"]["mode"] == "denylist"
    assert values["egressProxy"]["allowlist"]["managedByApi"] is True


@needs_helm
@pytest.mark.parametrize("mode", ["denylist", "allowlist"])
def test_sandbox_networkpolicy_still_only_dns_and_proxy(tmp_path, mode) -> None:
    documents = _render(tmp_path, {"egressProxy": {"mode": mode}})

    policy = _find(documents, "NetworkPolicy", "citadel-sandbox")
    egress = policy["spec"]["egress"]
    assert len(egress) == 2
    dns, proxy = egress
    assert dns["to"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        }
    ]
    assert sorted((port["protocol"], port["port"]) for port in dns["ports"]) == [
        ("TCP", 53),
        ("UDP", 53),
    ]
    [proxy_peer] = proxy["to"]
    assert set(proxy_peer) == {"podSelector"}
    assert proxy_peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == (
        "egress-proxy"
    )
    assert proxy["ports"] == [{"protocol": "TCP", "port": 3128}]


@needs_docker
def test_compose_shares_the_include_only_between_api_and_proxy(tmp_path) -> None:
    env_file = tmp_path / "installation.env"
    env_file.write_text(
        "\n".join(
            [
                "COMPOSE_PROJECT_NAME=opencitadel-egress-contract",
                "COMPOSE_PROFILES=local,fixed-sandbox",
                f"OPENCITADEL_ENV_FILE={env_file}",
                "POSTGRES_ADMIN_PASSWORD=admin-password-for-egress-contract",
                "POSTGRES_MIGRATION_PASSWORD=migration-password-for-egress-contract",
                "POSTGRES_PASSWORD=application-password-for-egress-contract",
                "POSTGRES_KERNEL_PASSWORD=kernel-password-for-egress-contract",
                "SANDBOX_BROKER_TOKEN=broker-token-for-egress-contract-32",
                "SANDBOX_TOKEN_SEED=sandbox-seed-for-egress-contract-32",
                "API_KEY_SECRET=api-key-secret-for-egress-contract-32",
                "AUDIT_SIGNING_KEY=audit-secret-for-egress-contract-32",
                "JWT_SECRET=jwt-secret-for-egress-contract-32",
                "SESSION_SECRET=session-secret-for-egress-contract-32",
                "REDIS_PASSWORD=redis-password-for-egress-contract",
                "MINIO_SECRET_KEY=minio-password-for-egress-contract",
            ]
        )
        + "\n"
    )
    completed = subprocess.run(
        [DOCKER, "compose", "--env-file", str(env_file), "config", "--format", "json"],
        cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    services = json.loads(completed.stdout)["services"]

    def volume_targets(service: str) -> dict[str, dict]:
        return {
            mount["target"]: mount
            for mount in services[service].get("volumes", [])
            if mount.get("source") == "squid-conf-d"
        }

    api_mounts = volume_targets("opencitadel-api")
    assert list(api_mounts) == ["/var/lib/opencitadel/egress-conf.d"]
    api_env = services["opencitadel-api"]["environment"]
    assert api_env["EGRESS_POLICY_PUBLISHER"] == "file"
    assert api_env["EGRESS_POLICY_CONF_DIR"] == "/var/lib/opencitadel/egress-conf.d"
    depends_on = services["opencitadel-api"]["depends_on"]
    assert depends_on["opencitadel-sandbox-egress"]["condition"] == "service_healthy"

    egress = services["opencitadel-sandbox-egress"]
    assert list(volume_targets("opencitadel-sandbox-egress")) == ["/etc/squid/opencitadel.d"]
    assert egress["entrypoint"] == [
        "/bin/bash",
        "/usr/local/bin/opencitadel-egress-entrypoint.sh",
    ]
    assert egress["environment"]["EGRESS_CONF_DIR"] == "/etc/squid/opencitadel.d"
    assert egress["environment"]["EGRESS_CONF_OWNER"] == "10001"
    assert egress["environment"]["EGRESS_PROXY_MODE"] == "denylist"

    for name, service in services.items():
        if name in {"opencitadel-api", "opencitadel-sandbox-egress"}:
            continue
        assert not any(
            mount.get("source") == "squid-conf-d" for mount in service.get("volumes", [])
        ), name
        assert "EGRESS_POLICY_PUBLISHER" not in (service.get("environment") or {}), name
