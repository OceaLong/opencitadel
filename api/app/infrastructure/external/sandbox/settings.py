"""Immutable Sandbox deployment topology and one policy-bound decision."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from app.domain.runtime_policy import SandboxOperationsPolicy
from app.infrastructure.external.sandbox.driver_resolve import (
    SandboxDriverName,
    resolve_sandbox_driver,
)
from app.infrastructure.observability.admission_metrics import (
    record_chromium_sandbox_fallback,
)
from core.config import DeploymentSettings

_DOCKER_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)?$")
_RESERVED_SANDBOX_LABELS = {
    "opencitadel.io/sandbox",
    "opencitadel.io/ephemeral",
    "opencitadel.io/operations-revision",
}
# Docker ``--runtime`` names (runc, runsc, sysbox-runc, ...).
_DOCKER_RUNTIME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_NO_SANDBOX = "--no-sandbox"
_ACCEPTANCE_OWNERSHIP_LABELS = {
    "com.docker.compose.project",
    "com.opencitadel.acceptance.project",
    "com.opencitadel.acceptance.run",
}


def _optional(value: str) -> str | None:
    normalized = value.strip()
    return normalized or None


@dataclass(frozen=True, slots=True)
class SandboxDeployment:
    """Restart-bound topology; contains no live resource policy or secret."""

    driver: SandboxDriverName
    address: str | None
    image: str | None
    name_prefix: str | None
    network: str | None
    chrome_args: str
    https_proxy: str | None
    http_proxy: str | None
    no_proxy: str | None
    k8s_namespace: str
    k8s_pod_label: str
    labels: Mapping[str, str] = field(default_factory=dict)
    # Docker driver only: container runtime (``SANDBOX_RUNTIME``); None keeps
    # the Docker daemon's default runtime.
    runtime: str | None = None

    def __post_init__(self) -> None:
        if self.driver not in {"docker", "kubernetes"}:
            raise ValueError("sandbox driver must be docker or kubernetes")
        if self.runtime is not None and not _DOCKER_RUNTIME_PATTERN.fullmatch(self.runtime):
            raise ValueError("sandbox runtime must be a Docker runtime name")
        try:
            shlex.split(self.chrome_args)
        except ValueError as exc:
            raise ValueError("sandbox Chromium args must be shell-quoted correctly") from exc
        if not self.k8s_namespace:
            raise ValueError("sandbox Kubernetes namespace must not be empty")
        key, separator, value = self.k8s_pod_label.partition("=")
        if separator != "=" or not key.strip() or not value.strip():
            raise ValueError("sandbox Kubernetes pod label must use key=value")
        normalized: dict[str, str] = {}
        for label_key, label_value in self.labels.items():
            if not isinstance(label_key, str) or not _DOCKER_LABEL_PATTERN.fullmatch(label_key):
                raise ValueError("sandbox labels contain an invalid Docker label key")
            if label_key in _RESERVED_SANDBOX_LABELS:
                raise ValueError("sandbox labels cannot override runtime-managed labels")
            if not isinstance(label_value, str) or not label_value.strip():
                raise ValueError("sandbox labels must have non-empty string values")
            normalized[label_key] = label_value.strip()
        acceptance_keys = _ACCEPTANCE_OWNERSHIP_LABELS.intersection(normalized)
        if acceptance_keys and acceptance_keys != _ACCEPTANCE_OWNERSHIP_LABELS:
            raise ValueError("sandbox labels must provide the complete acceptance ownership set")
        object.__setattr__(self, "labels", MappingProxyType(dict(sorted(normalized.items()))))

    @classmethod
    def from_settings(cls, settings: DeploymentSettings) -> SandboxDeployment:
        return cls(
            driver=resolve_sandbox_driver(settings.sandbox_driver),
            address=_optional(settings.sandbox_address),
            image=_optional(settings.sandbox_image),
            name_prefix=_optional(settings.sandbox_name_prefix),
            network=_optional(settings.sandbox_network),
            chrome_args=settings.sandbox_chrome_args.strip(),
            https_proxy=_optional(settings.sandbox_https_proxy),
            http_proxy=_optional(settings.sandbox_http_proxy),
            no_proxy=_optional(settings.sandbox_no_proxy),
            k8s_namespace=settings.sandbox_k8s_namespace.strip(),
            k8s_pod_label=settings.sandbox_k8s_pod_label.strip(),
            labels=settings.sandbox_labels,
            runtime=_optional(settings.sandbox_runtime),
        )


@dataclass(frozen=True, slots=True)
class SandboxEffectiveSettings:
    """Exact deployment/policy pair used for one Sandbox decision."""

    deployment: SandboxDeployment
    operations_revision_id: UUID
    policy: SandboxOperationsPolicy


@dataclass(frozen=True, slots=True)
class SandboxHostAccess:
    """Injected process connectivity; kept separate from effective policy evidence."""

    environment: str
    broker_url: str | None
    broker_token: str | None
    redis_host: str
    redis_port: int
    redis_db: int
    redis_password: str | None
    # Seed used to derive per-sandbox data-plane bearer tokens. Defaults to ""
    # so dev/test still yields a deterministic (if unauthenticated-strength)
    # token; production enforces a strong value in DeploymentSettings.
    token_seed: str = ""

    @classmethod
    def from_settings(cls, settings: DeploymentSettings) -> SandboxHostAccess:
        return cls(
            environment=settings.env.strip().lower(),
            broker_url=_optional(settings.sandbox_broker_url),
            broker_token=_optional(settings.sandbox_broker_token),
            redis_host=settings.redis_host,
            redis_port=settings.redis_port,
            redis_db=settings.redis_db,
            redis_password=settings.redis_password,
            token_seed=settings.sandbox_token_seed,
        )


def resolve_chrome_args(
    base: str,
    *,
    mode: Literal["auto", "enabled", "disabled"],
    runtime_class_user_namespaces: bool,
) -> tuple[str, bool]:
    """Chromium flags for one sandbox and whether ``--no-sandbox`` was applied.

    ======== ============================== =========================
    mode     runtime_class_user_namespaces  Chromium sandbox
    ======== ============================== =========================
    disabled any                            off (``--no-sandbox``)
    enabled  any                            on (flag removed)
    auto     true                           on (flag removed)
    auto     false                          off, counted as fallback
    ======== ============================== =========================

    ``enabled`` strips ``--no-sandbox`` even when the deployment args carry
    it: if the runtime cannot host the Chromium sandbox the browser fails to
    start visibly rather than silently running unsandboxed.
    """
    # Parsed like supervisord parses the Chromium command line (shlex), so a
    # quoted argument stays one argument; every ``--no-sandbox`` /
    # ``--no-sandbox=<value>`` spelling is removed before the decision.
    args = [arg for arg in shlex.split(base) if not _is_no_sandbox(arg)]
    if mode == "enabled" or (mode == "auto" and runtime_class_user_namespaces):
        return shlex.join(args), False
    if mode == "auto":
        record_chromium_sandbox_fallback("runtime_without_user_namespaces")
    return shlex.join([*args, _NO_SANDBOX]), True


def _is_no_sandbox(arg: str) -> bool:
    return arg == _NO_SANDBOX or arg.startswith(f"{_NO_SANDBOX}=")


__all__ = [
    "SandboxDeployment",
    "SandboxEffectiveSettings",
    "SandboxHostAccess",
    "resolve_chrome_args",
]
