"""Closed, fail-closed resource envelope for untrusted Sandbox containers."""

from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.runtime_policy import SandboxOperationsPolicy
from app.infrastructure.external.sandbox.settings import (
    SandboxDeployment,
    resolve_chrome_args,
)


class SandboxContainerPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ttl_minutes: int = Field(ge=1, le=10_080)
    memory_limit: str = Field(pattern=r"^[1-9][0-9]*[kKmMgG]$")
    cpu_limit: float = Field(ge=0.1, le=128)
    pids_limit: int = Field(ge=16, le=32_768)
    # Defaults keep broker requests from callers predating these fields valid.
    chromium_sandbox: Literal["auto", "enabled", "disabled"] = "auto"
    runtime_class_user_namespaces: bool = False

    @classmethod
    def from_operations(cls, policy: SandboxOperationsPolicy) -> Self:
        return cls(
            ttl_minutes=policy.ttl_minutes,
            memory_limit=policy.memory_limit,
            cpu_limit=policy.cpu_limit,
            pids_limit=policy.pids_limit,
            chromium_sandbox=policy.chromium_sandbox,
            runtime_class_user_namespaces=policy.runtime_class_user_namespaces,
        )


class CreateSandboxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    operations_revision_id: UUID
    policy: SandboxContainerPolicy
    access_token: str = ""


def build_docker_sandbox_config(
    deployment: SandboxDeployment,
    policy: SandboxContainerPolicy,
    container_name: str,
    *,
    operations_revision_id: UUID,
    access_token: str = "",
) -> dict[str, Any]:
    chrome_args, _ = resolve_chrome_args(
        deployment.chrome_args,
        mode=policy.chromium_sandbox,
        runtime_class_user_namespaces=policy.runtime_class_user_namespaces,
    )

    config: dict[str, Any] = {
        "image": deployment.image,
        "name": container_name,
        "detach": True,
        "remove": True,
        "init": True,
        "user": "1000:1000",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": {
            "/tmp": "rw,nosuid,nodev,noexec,size=256m,mode=1777",
            "/run": "rw,nosuid,nodev,noexec,size=32m,mode=0755",
            "/home/ubuntu": "rw,nosuid,nodev,size=768m,uid=1000,gid=1000,mode=0700",
        },
        "shm_size": "256m",
        "environment": {
            "SERVER_TIMEOUT_MINUTES": str(policy.ttl_minutes),
            "SANDBOX_ACCESS_TOKEN": access_token,
            "CHROME_ARGS": chrome_args,
            "HTTPS_PROXY": deployment.https_proxy or "",
            "HTTP_PROXY": deployment.http_proxy or "",
            "NO_PROXY": deployment.no_proxy or "",
            "https_proxy": deployment.https_proxy or "",
            "http_proxy": deployment.http_proxy or "",
            "no_proxy": deployment.no_proxy or "",
            "HOME": "/home/ubuntu",
        },
        "labels": {
            **deployment.labels,
            "opencitadel.io/sandbox": "true",
            "opencitadel.io/ephemeral": "true",
            "opencitadel.io/operations-revision": str(operations_revision_id),
        },
        "mem_limit": policy.memory_limit,
        "memswap_limit": policy.memory_limit,
        "nano_cpus": int(policy.cpu_limit * 1_000_000_000),
        "pids_limit": policy.pids_limit,
    }
    if deployment.network:
        config["network"] = deployment.network
    if deployment.runtime:
        config["runtime"] = deployment.runtime
    return config


__all__ = [
    "CreateSandboxRequest",
    "SandboxContainerPolicy",
    "build_docker_sandbox_config",
]
