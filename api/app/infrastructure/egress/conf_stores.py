"""Stores for the egress proxy allowlist include (API process only).

``file``: the API and the egress proxy share a volume (Compose). The file is
written to a dot-prefixed temporary name that never matches the proxy's
``*.conf`` include glob, fsynced and renamed over ``allowlist.conf``, so the
proxy never reads a half-written file.

``configmap``: the API replaces one key of one ConfigMap (Kubernetes). The
Helm chart grants ``get``/``update`` on that ConfigMap name only. Kubelet
propagates ConfigMap volume updates with a delay (sync period plus cache TTL,
about a minute by default) before the proxy's poll loop sees them.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.application.services.egress_policy_publisher import (
    EgressConfConflictError,
    EgressConfSnapshot,
    EgressPolicyPublisher,
)
from app.infrastructure.egress.squid_config import render_allowlist_conf

ALLOWLIST_FILE_NAME = "allowlist.conf"
_SERVICE_ACCOUNT_NAMESPACE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
_DNS1123_SUBDOMAIN = re.compile(
    r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
)


class FileEgressConfStore:
    def __init__(self, directory: Path | str, *, file_name: str = ALLOWLIST_FILE_NAME) -> None:
        self._directory = Path(directory)
        self._path = self._directory / file_name

    def _read_sync(self) -> EgressConfSnapshot:
        try:
            return EgressConfSnapshot(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return EgressConfSnapshot(None)

    def _write_sync(self, content: str) -> None:
        fd, temp_name = tempfile.mkstemp(
            dir=self._directory, prefix=f".{self._path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fchmod(handle.fileno(), 0o644)
                os.fsync(handle.fileno())
            os.replace(temp_name, self._path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name)
            raise
        directory_fd = os.open(self._directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    async def read(self) -> EgressConfSnapshot:
        return await asyncio.to_thread(self._read_sync)

    async def write(self, content: str, *, snapshot: EgressConfSnapshot) -> None:
        del snapshot  # single writer per volume; the rename is atomic
        await asyncio.to_thread(self._write_sync, content)


class ConfigMapEgressConfStore:
    def __init__(
        self,
        *,
        name: str,
        namespace: str,
        api: Any,
        api_exception: type[Exception],
        key: str = ALLOWLIST_FILE_NAME,
        request_timeout_seconds: float = 10.0,
    ) -> None:
        self._name = name
        self._namespace = namespace
        self._api = api
        self._api_exception = api_exception
        self._key = key
        # Bounds every Kubernetes API call (the SDK has no default timeout).
        self._timeout = request_timeout_seconds

    @classmethod
    def in_cluster(cls, *, name: str, namespace: str) -> ConfigMapEgressConfStore:
        from kubernetes import client, config
        from kubernetes.client.exceptions import ApiException

        config.load_incluster_config()
        return cls(
            name=name,
            namespace=namespace,
            api=client.CoreV1Api(),
            api_exception=ApiException,
        )

    def _read_sync(self) -> EgressConfSnapshot:
        config_map = self._api.read_namespaced_config_map(
            self._name, self._namespace, _request_timeout=self._timeout
        )
        data = config_map.data or {}
        return EgressConfSnapshot(data.get(self._key), token=config_map)

    def _write_sync(self, content: str, snapshot: EgressConfSnapshot) -> None:
        config_map = snapshot.token
        if config_map is None:
            raise EgressConfConflictError("ConfigMap was not read before writing")
        # Replace (``update`` verb) keeps metadata.resourceVersion from the read,
        # so a concurrent writer surfaces as 409 instead of a lost update.
        config_map.data = {**(config_map.data or {}), self._key: content}
        try:
            self._api.replace_namespaced_config_map(
                self._name, self._namespace, config_map, _request_timeout=self._timeout
            )
        except self._api_exception as exc:
            if getattr(exc, "status", None) == 409:
                raise EgressConfConflictError("ConfigMap changed concurrently") from exc
            raise

    async def read(self) -> EgressConfSnapshot:
        return await asyncio.to_thread(self._read_sync)

    async def write(self, content: str, *, snapshot: EgressConfSnapshot) -> None:
        await asyncio.to_thread(self._write_sync, content, snapshot)


class EgressPolicyPublisherSettings(BaseSettings):
    """API-only settings; other processes never publish proxy configuration."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    egress_policy_publisher: Literal["none", "file", "configmap"] = "none"
    egress_policy_conf_dir: str = "/var/lib/opencitadel/egress-conf.d"
    egress_policy_configmap_name: str = ""
    egress_policy_configmap_namespace: str = ""

    @model_validator(mode="after")
    def validate_target(self) -> EgressPolicyPublisherSettings:
        if (
            self.egress_policy_publisher == "file"
            and not Path(self.egress_policy_conf_dir).is_absolute()
        ):
            raise ValueError("EGRESS_POLICY_CONF_DIR must be an absolute path")
        if self.egress_policy_publisher == "configmap":
            for label, value, required in (
                ("EGRESS_POLICY_CONFIGMAP_NAME", self.egress_policy_configmap_name, True),
                (
                    "EGRESS_POLICY_CONFIGMAP_NAMESPACE",
                    self.egress_policy_configmap_namespace,
                    False,
                ),
            ):
                if (value or required) and (
                    len(value) > 253 or not _DNS1123_SUBDOMAIN.fullmatch(value)
                ):
                    raise ValueError(f"{label} must be a DNS-1123 name")
        return self


def build_egress_policy_publisher(
    settings: EgressPolicyPublisherSettings,
) -> EgressPolicyPublisher | None:
    if settings.egress_policy_publisher == "none":
        return None
    if settings.egress_policy_publisher == "file":
        store: Any = FileEgressConfStore(settings.egress_policy_conf_dir)
    else:
        namespace = settings.egress_policy_configmap_namespace or (
            _SERVICE_ACCOUNT_NAMESPACE.read_text(encoding="utf-8").strip()
        )
        store = ConfigMapEgressConfStore.in_cluster(
            name=settings.egress_policy_configmap_name, namespace=namespace
        )
    return EgressPolicyPublisher(store=store, render=render_allowlist_conf)


__all__ = [
    "ALLOWLIST_FILE_NAME",
    "ConfigMapEgressConfStore",
    "EgressPolicyPublisherSettings",
    "FileEgressConfStore",
    "build_egress_policy_publisher",
]
