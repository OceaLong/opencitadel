"""Chromium sandbox mode resolution and its passthrough to both drivers (P4-A20)."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.domain.runtime_policy import SandboxOperationsPolicy
from app.infrastructure.external.sandbox.kubernetes_sandbox import KubernetesSandbox
from app.infrastructure.external.sandbox.sandbox_container_policy import (
    SandboxContainerPolicy,
    build_docker_sandbox_config,
)
from app.infrastructure.external.sandbox.settings import (
    SandboxDeployment,
    SandboxEffectiveSettings,
    resolve_chrome_args,
)
from app.infrastructure.observability import admission_metrics
from core.config import DeploymentSettings

PROXY = "--proxy-server=http://egress:3128"


def _fallbacks() -> float:
    counter = admission_metrics.SANDBOX_CHROMIUM_SANDBOX_FALLBACK
    assert counter is not None
    return counter.labels(reason="runtime_without_user_namespaces")._value.get()


def test_chromium_auto_keeps_no_sandbox_under_runc_and_removes_under_userns() -> None:
    before = _fallbacks()
    args, applied = resolve_chrome_args(PROXY, mode="auto", runtime_class_user_namespaces=False)
    assert args.split() == [PROXY, "--no-sandbox"]
    assert applied is True
    assert _fallbacks() == before + 1

    args, applied = resolve_chrome_args(
        f"{PROXY} --no-sandbox", mode="auto", runtime_class_user_namespaces=True
    )
    assert args == PROXY
    assert applied is False
    assert _fallbacks() == before + 1


@pytest.mark.parametrize("userns", [False, True])
def test_chromium_enabled_disabled_explicit(userns) -> None:
    before = _fallbacks()
    enabled, applied = resolve_chrome_args(
        f"--no-sandbox {PROXY} --no-sandbox", mode="enabled", runtime_class_user_namespaces=userns
    )
    # "enabled" never passes --no-sandbox, even if the deployment args carry it.
    assert enabled == PROXY
    assert applied is False

    disabled, applied = resolve_chrome_args(
        PROXY, mode="disabled", runtime_class_user_namespaces=userns
    )
    assert disabled.split() == [PROXY, "--no-sandbox"]
    assert applied is True
    # An explicit operator choice is not a fallback.
    assert _fallbacks() == before


def test_disabled_does_not_duplicate_the_flag() -> None:
    args, applied = resolve_chrome_args(
        f"{PROXY} --no-sandbox", mode="disabled", runtime_class_user_namespaces=False
    )
    assert args.split().count("--no-sandbox") == 1
    assert applied is True


def _deployment(**overrides) -> SandboxDeployment:
    values = {
        "driver": "docker",
        "address": None,
        "image": "sandbox:test",
        "name_prefix": "opencitadel-sandbox",
        "network": None,
        "chrome_args": PROXY,
        "https_proxy": None,
        "http_proxy": None,
        "no_proxy": None,
        "k8s_namespace": "default",
        "k8s_pod_label": "app=opencitadel-sandbox",
    }
    values.update(overrides)
    return SandboxDeployment(**values)


def _docker_config(deployment, **policy):
    return build_docker_sandbox_config(
        deployment,
        SandboxContainerPolicy.from_operations(SandboxOperationsPolicy(**policy)),
        "opencitadel-sandbox-a1b2c3d4",
        operations_revision_id=uuid4(),
    )


def test_docker_config_follows_chromium_policy() -> None:
    default = _docker_config(_deployment())
    assert "--no-sandbox" in default["environment"]["CHROME_ARGS"].split()

    enabled = _docker_config(
        _deployment(chrome_args=f"{PROXY} --no-sandbox"), chromium_sandbox="enabled"
    )
    assert "--no-sandbox" not in enabled["environment"]["CHROME_ARGS"].split()

    userns = _docker_config(_deployment(), runtime_class_user_namespaces=True)
    assert "--no-sandbox" not in userns["environment"]["CHROME_ARGS"].split()


def test_container_policy_defaults_accept_requests_from_older_callers() -> None:
    policy = SandboxContainerPolicy(
        ttl_minutes=60, memory_limit="2g", cpu_limit=2.0, pids_limit=512
    )
    assert policy.chromium_sandbox == "auto"
    assert policy.runtime_class_user_namespaces is False


def test_docker_config_honors_sandbox_runtime() -> None:
    assert "runtime" not in _docker_config(_deployment())
    assert _docker_config(_deployment(runtime="runsc"))["runtime"] == "runsc"
    assert _docker_config(_deployment(runtime="sysbox-runc"))["runtime"] == "sysbox-runc"


def test_sandbox_runtime_setting_reaches_the_deployment(monkeypatch) -> None:
    monkeypatch.setenv("SANDBOX_RUNTIME", "sysbox-runc")
    settings = DeploymentSettings(env="test")
    assert SandboxDeployment.from_settings(settings).runtime == "sysbox-runc"
    monkeypatch.delenv("SANDBOX_RUNTIME")
    assert SandboxDeployment.from_settings(DeploymentSettings(env="test")).runtime is None


@pytest.mark.parametrize("runtime", ["Run SC", "runsc;rm", "-x"])
def test_sandbox_runtime_rejects_invalid_names(runtime) -> None:
    with pytest.raises(ValueError, match="Docker runtime name"):
        _deployment(runtime=runtime)


def test_kubernetes_pod_env_follows_chromium_policy(monkeypatch) -> None:
    class _Client:
        def __getattr__(self, name: str):
            del name
            return lambda **kwargs: SimpleNamespace(**kwargs)

    module = ModuleType("kubernetes")
    module.client = _Client()
    monkeypatch.setitem(sys.modules, "kubernetes", module)
    api = SimpleNamespace(
        create_namespaced_pod=MagicMock(),
        read_namespaced_pod=MagicMock(
            return_value=SimpleNamespace(status=SimpleNamespace(phase="Running", pod_ip="10.0.0.9"))
        ),
        delete_namespaced_pod=MagicMock(),
    )
    monkeypatch.setattr(KubernetesSandbox, "_api", classmethod(lambda cls: api))

    def chrome_args(**policy) -> list[str]:
        settings = SandboxEffectiveSettings(
            deployment=_deployment(driver="kubernetes"),
            operations_revision_id=uuid4(),
            policy=SandboxOperationsPolicy(**policy),
        )
        KubernetesSandbox._create_pod_sync(settings, "opencitadel-sandbox-a1b2c3d4")
        pod = api.create_namespaced_pod.call_args.kwargs["body"]
        env = {item.name: item.value for item in pod.spec.containers[0].env}
        return env["CHROME_ARGS"].split()

    assert "--no-sandbox" in chrome_args()
    assert "--no-sandbox" not in chrome_args(
        runtime_class_name="kata", runtime_class_user_namespaces=True
    )
    assert "--no-sandbox" not in chrome_args(chromium_sandbox="enabled")
    assert "--no-sandbox" in chrome_args(
        chromium_sandbox="disabled", runtime_class_user_namespaces=True
    )


@pytest.mark.parametrize(
    "spelling", ["--no-sandbox", "--no-sandbox=true", "--no-sandbox=", "--no-sandbox=1"]
)
@pytest.mark.parametrize("mode", ["enabled", "auto"])
def test_every_no_sandbox_spelling_is_stripped_when_sandbox_is_on(spelling, mode) -> None:
    args, applied = resolve_chrome_args(
        f"{spelling} {PROXY} {spelling}", mode=mode, runtime_class_user_namespaces=True
    )
    assert args == PROXY
    assert applied is False


def test_disabled_normalises_no_sandbox_spellings_to_one_flag() -> None:
    args, applied = resolve_chrome_args(
        f"--no-sandbox=true {PROXY}", mode="disabled", runtime_class_user_namespaces=False
    )
    assert args == f"{PROXY} --no-sandbox"
    assert applied is True


def test_quoted_arguments_keep_their_quoting() -> None:
    import shlex

    base = "--user-agent='Citadel Bot 1.0' --lang=\"zh CN\" --no-sandbox --flag=a\\ b"
    args, _ = resolve_chrome_args(base, mode="enabled", runtime_class_user_namespaces=False)
    assert shlex.split(args) == ["--user-agent=Citadel Bot 1.0", "--lang=zh CN", "--flag=a b"]
    # Not a substring/whitespace split: no argument was torn apart.
    assert "--no-sandbox" not in args


def test_unbalanced_chrome_args_are_rejected_at_configuration() -> None:
    with pytest.raises(ValueError, match="shell-quoted"):
        _deployment(chrome_args="--user-agent='broken")
