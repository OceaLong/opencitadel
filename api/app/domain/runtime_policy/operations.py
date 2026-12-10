"""Immutable revisions for live admission, safety, and maintenance policy."""

import ipaddress
import re
from enum import StrEnum
from typing import ClassVar, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class _OperationsPolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PatrolAdmissionMode(StrEnum):
    ACCEPTING = "accepting"
    PAUSED = "paused"


class PatrolRemediationMode(StrEnum):
    DISABLED = "disabled"
    PROPOSE_ONLY = "propose_only"
    ENABLED = "enabled"


class TrafficPolicy(_OperationsPolicyModel):
    rate_limit_enabled: bool = True
    requests_per_minute: int = Field(default=120, ge=1, le=100_000)
    auth_requests_per_minute: int = Field(default=10, ge=1, le=100_000)
    session_stream_interval_seconds: int = Field(default=15, ge=1, le=3_600)


class SchedulerPolicy(_OperationsPolicyModel):
    enabled: bool = True
    poll_interval_seconds: float = Field(default=10.0, ge=0.1, le=3_600)
    max_concurrent_jobs: int = Field(default=5, ge=1, le=1_000)
    leader_lease_seconds: int = Field(default=30, ge=1, le=3_600)
    webhook_idempotency_ttl_seconds: int = Field(default=600, ge=1, le=604_800)


class PatrolOperationsPolicy(_OperationsPolicyModel):
    admission: PatrolAdmissionMode = PatrolAdmissionMode.ACCEPTING
    remediation: PatrolRemediationMode = PatrolRemediationMode.DISABLED


class ApprovalOperationsPolicy(_OperationsPolicyModel):
    # How long a human approval may sit pending before it is expired and the
    # waiting Run is advanced (see RunAggregate._decide_RequestApproval). Default
    # one day; range 1 minute .. 30 days.
    ttl_minutes: int = Field(default=1440, ge=1, le=43_200)


class DelegationOperationsPolicy(_OperationsPolicyModel):
    auto_approve_read_only: bool = False


# Kubernetes RuntimeClass names are DNS-1123 subdomains; empty = default runtime.
_DNS1123_SUBDOMAIN = r"^$|^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"

ChromiumSandboxMode = Literal["auto", "enabled", "disabled"]


class SandboxOperationsPolicy(_OperationsPolicyModel):
    # Added after the b1e268a1 baseline; see ``canonical_policy_payload``.
    POST_BASELINE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"runtime_class_name", "runtime_class_user_namespaces", "chromium_sandbox"}
    )

    ttl_minutes: int = Field(default=60, ge=1, le=10_080)
    cleanup_interval_seconds: int = Field(default=300, ge=1, le=3_600)
    memory_limit: str = Field(default="2g", pattern=r"^[1-9][0-9]*[kKmMgG]$")
    cpu_limit: float = Field(default=2.0, ge=0.1, le=128)
    pids_limit: int = Field(default=512, ge=16, le=32_768)
    pool_enabled: bool = True
    pool_size: int = Field(default=2, ge=0, le=100)
    idle_timeout_minutes: int = Field(default=30, ge=1, le=1_440)
    warmup_retry_interval_seconds: float = Field(default=0.5, ge=0.05, le=60)
    warmup_max_retries: int = Field(default=30, ge=1, le=1_000)
    max_sandboxes_per_node: int = Field(default=4, ge=1, le=1_000)
    max_dynamic_sandboxes_global: int = Field(default=0, ge=0, le=100_000)
    admission_min_host_available_mb: int = Field(default=3_072, ge=0, le=1_048_576)
    admission_reclaim_target_mb: int = Field(default=4_096, ge=0, le=1_048_576)
    admission_poll_interval_seconds: float = Field(default=2.0, ge=0.05, le=300)
    admission_settle_seconds: float = Field(default=8.0, ge=0, le=3_600)
    admission_reclaim_enabled: bool = True
    reclaim_leader_lease_seconds: int = Field(default=15, ge=1, le=3_600)
    # Kubernetes driver only: Pod ``runtimeClassName`` (e.g. gvisor, kata).
    runtime_class_name: str = Field(default="", max_length=253, pattern=_DNS1123_SUBDOMAIN)
    # Operator assertion that the sandbox runtime gives the container user
    # namespaces Chromium can use for its own sandbox (decides ``auto`` below).
    runtime_class_user_namespaces: bool = False
    # auto: Chromium sandbox on only when runtime_class_user_namespaces is true;
    # enabled: never pass --no-sandbox; disabled: always pass --no-sandbox.
    chromium_sandbox: ChromiumSandboxMode = "auto"

    @model_validator(mode="after")
    def validate_pool_and_reclaim(self) -> "SandboxOperationsPolicy":
        if self.pool_enabled and self.pool_size < 1:
            raise ValueError("pool_size must be positive when pool_enabled is true")
        if (
            self.admission_reclaim_enabled
            and self.admission_reclaim_target_mb < self.admission_min_host_available_mb
        ):
            raise ValueError(
                "admission_reclaim_target_mb must be at least admission_min_host_available_mb"
            )
        return self


class ResourceVersionGcPolicy(_OperationsPolicyModel):
    enabled: bool = False
    retention_count: int = Field(default=10, ge=0, le=10_000)
    retention_min_days: int = Field(default=30, ge=0, le=36_500)
    batch_size: int = Field(default=50, ge=1, le=500)


class ResourceGcPolicy(_OperationsPolicyModel):
    knowledge_base: ResourceVersionGcPolicy = Field(default_factory=ResourceVersionGcPolicy)


class PatrolRetentionPolicy(_OperationsPolicyModel):
    run_days: int = Field(default=30, ge=1, le=90)
    finding_days: int = Field(default=30, ge=1, le=90)
    collector_evidence_days: int = Field(default=7, ge=1, le=90)
    cleanup_batch_size: int = Field(default=100, ge=1, le=1_000)


def _idna_to_ascii(host: str, *, check_ascii_xn: bool = True) -> str:
    """Punycode ``host``; raise ``UnicodeError`` when IDNA mapping would change it.

    IDNA 2003 nameprep silently maps some input (``ß`` -> ``ss``, full-width
    and compatibility characters, ...), so the stored name would differ from
    the one the operator typed. Such labels, and ``xn--`` labels that do not
    round-trip, are rejected instead of mapped. ``check_ascii_xn=False`` skips
    the ``xn--`` check for already-ASCII input (stored source access entries).
    """
    labels = []
    for label in host.split("."):
        encoded = label.encode("idna").decode("ascii") if label else label
        if label and (not label.isascii() or (check_ascii_xn and label.startswith("xn--"))):
            decoded = encoded.encode("ascii").decode("idna")
            if (decoded.encode("idna").decode("ascii") != encoded) or (
                not label.isascii() and decoded != label
            ):
                raise UnicodeError(f"IDNA mapping changes the label {label!r}")
        labels.append(encoded)
    return ".".join(labels)


def _normalize_host_pattern(value: str) -> str:
    normalized = value.strip().lower().rstrip(".")
    if not normalized:
        raise ValueError("source access host patterns must not be empty")
    if "://" in normalized or "/" in normalized:
        raise ValueError("source access entries must be host names, not URLs")
    try:
        # Only Unicode input can be mapped by IDNA; every stored entry is the
        # ASCII output of an earlier normalization, so revisions written before
        # the round-trip check (including ``xn--`` entries) keep loading. The
        # strict ``xn--`` check applies to egress allowlist hosts only.
        return _idna_to_ascii(normalized, check_ascii_xn=False)
    except UnicodeError as exc:
        raise ValueError("source access host pattern is invalid") from exc


class SourceAccessPolicy(_OperationsPolicyModel):
    url_allowlist: tuple[str, ...] = ()
    url_denylist: tuple[str, ...] = ()

    @field_validator("url_allowlist", "url_denylist", mode="before")
    @classmethod
    def normalize_patterns(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("source access lists must be arrays")
        return tuple(sorted({_normalize_host_pattern(str(item)) for item in value}))

    @model_validator(mode="after")
    def reject_overlap(self) -> "SourceAccessPolicy":
        overlap = set(self.url_allowlist).intersection(self.url_denylist)
        if overlap:
            raise ValueError("a source host cannot be both allowed and denied")
        return self


# Deployment-global egress allowlist (Squid ``dstdomain``). Entries come from
# ``source_access.url_allowlist`` and are written into a proxy config file, so
# the grammar is strict: LDH labels only, at least two labels, a non-numeric
# top-level label (no IP literals), RFC 1035 length limits.
MAX_EGRESS_ALLOWLIST_ENTRIES = 1_000
_EGRESS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_EGRESS_DOMAIN = re.compile(rf"^(?:{_EGRESS_LABEL}\.)+{_EGRESS_LABEL}$")
_IP_PART = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$")
# Registrable-name guard: an allowlist entry equal to a public suffix would
# allow every site under it. A small built-in list of common multi-label
# suffixes, not the full Public Suffix List (documented limitation).
MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    {
        "ac.jp",
        "ac.uk",
        "co.id",
        "co.il",
        "co.in",
        "co.jp",
        "co.kr",
        "co.nz",
        "co.th",
        "co.uk",
        "co.za",
        "com.ar",
        "com.au",
        "com.br",
        "com.cn",
        "com.hk",
        "com.my",
        "com.mx",
        "com.sg",
        "com.tr",
        "com.tw",
        "com.ua",
        "com.vn",
        "edu.au",
        "edu.cn",
        "gov.au",
        "gov.cn",
        "gov.uk",
        "ne.jp",
        "net.au",
        "net.cn",
        "net.uk",
        "or.jp",
        "org.au",
        "org.cn",
        "org.uk",
        "github.io",
        "gitlab.io",
        "pages.dev",
        "vercel.app",
        "netlify.app",
        "herokuapp.com",
        "appspot.com",
        "web.app",
        "firebaseapp.com",
    }
)
EgressProxyMode = Literal["denylist", "allowlist"]


def normalize_egress_domain(value: str) -> str:
    """Return the punycode host an egress allowlist entry stands for.

    ``example.com``, ``.example.com`` and ``*.example.com`` all mean the host
    and every subdomain (the same rule ``source_access`` host matching uses).
    Raises ``ValueError`` for anything that is not a plain DNS name.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("egress allowlist entries must be non-empty host names")
    if any(ch.isspace() or not ch.isprintable() or ch in "#;\"'%" for ch in value):
        raise ValueError("egress allowlist entries must not contain spaces or control characters")
    host = value.lower()
    if host.startswith("*."):
        host = host[2:]
    elif host.startswith("."):
        host = host[1:]
    host = host.removesuffix(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError("egress allowlist entries must be host names, not IP addresses")
    try:
        host = _idna_to_ascii(host)
    except UnicodeError as exc:
        raise ValueError(
            "egress allowlist entry is not a valid host name (IDNA mapping would change it)"
        ) from exc
    if len(host) > 253 or not _EGRESS_DOMAIN.fullmatch(host):
        raise ValueError("egress allowlist entry is not a valid host name")
    labels = host.split(".")
    if _IP_PART.fullmatch(labels[-1]) or all(_IP_PART.fullmatch(label) for label in labels):
        raise ValueError("egress allowlist entries must be host names, not IP addresses")
    if host in MULTI_LABEL_PUBLIC_SUFFIXES:
        raise ValueError("egress allowlist entries must not be a public suffix")
    return host


class EgressProxyOperationsPolicy(_OperationsPolicyModel):
    """Deployment-global sandbox egress proxy mode.

    ``denylist`` (default): private, link-local and metadata destinations are
    denied, everything else is allowed. ``allowlist``: those denies still apply
    first; then only ``source_access.url_allowlist`` hosts (and subdomains) are
    allowed and everything else is denied. An empty allowlist denies all egress.
    """

    mode: EgressProxyMode = "denylist"


def _normalized_names(value: object, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"kill switch {label} must be an array")
    names = set()
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"kill switch {label} must be strings")
        name = item.strip()
        if not name:
            raise ValueError(f"kill switch {label} must not be empty")
        names.add(name)
    return tuple(sorted(names))


class KillSwitchPolicy(_OperationsPolicyModel):
    """Emergency deny list read live at tool freeze and send time.

    It can only deny: a hit turns a call into ``deny``/``T3``/``KILL_SWITCH``;
    an entry never permits or lowers the tier of anything. Matching is exact
    (after trimming): ``tool_names`` against the model-visible tool name,
    ``integration_ids`` against the MCP/A2A integration the call is bound to,
    ``run_ids`` against the evaluating Run and every Run it was delegated from
    (so an entry stops that Run and all its descendants); for a remediation,
    its own execution Run or the patrol execution Run that proposed it, never
    the patrol run row. Remediation actions are matched by ``run_ids`` only
    (they are not tool calls and use no MCP/A2A integration, so ``tool_names``
    and ``integration_ids`` never stop them); to stop all remediation use
    ``patrol.remediation=disabled``.
    """

    tool_names: tuple[str, ...] = Field(
        default=(),
        description=(
            "Model-visible qualified tool names, matched exactly. Stop MCP/A2A "
            "tools through integration_ids: their model-visible names are "
            "qualified per integration. Kernel auto-retrieval is not a tool "
            "call and is not stopped by this list."
        ),
    )
    integration_ids: tuple[str, ...] = Field(
        default=(),
        description="MCP server ids or A2A agent identities; every tool they serve is denied.",
    )
    run_ids: tuple[UUID, ...] = Field(
        default=(),
        description=(
            "Execution Run ids; that Run and every Run it delegated to (its "
            "descendants) are denied."
        ),
    )

    @field_validator("tool_names", "integration_ids", mode="before")
    @classmethod
    def normalize_names(cls, value: object, info) -> tuple[str, ...]:
        return _normalized_names(value, label=info.field_name)

    @field_validator("run_ids", mode="after")
    @classmethod
    def normalize_run_ids(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return tuple(sorted(set(value), key=str))

    def matched_list(
        self,
        *,
        tool_name: str | None,
        integration_ids: tuple[str, ...] | frozenset[str] = (),
        run_id: UUID | None,
    ) -> str | None:
        """Name of the first list the call hits (for the operator log), else None."""
        if tool_name is not None and tool_name in self.tool_names:
            return "tool_names"
        if any(identity in self.integration_ids for identity in integration_ids):
            return "integration_ids"
        if run_id is not None and run_id in self.run_ids:
            return "run_ids"
        return None

    def matches(
        self,
        *,
        tool_name: str | None,
        integration_ids: tuple[str, ...] | frozenset[str] = (),
        run_id: UUID | None,
    ) -> bool:
        return (
            self.matched_list(tool_name=tool_name, integration_ids=integration_ids, run_id=run_id)
            is not None
        )


class OperationsPolicy(_OperationsPolicyModel):
    # Added after the b1e268a1 baseline; see ``canonical_policy_payload``.
    POST_BASELINE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"delegation", "kill_switch", "egress_proxy"}
    )

    traffic: TrafficPolicy = Field(default_factory=TrafficPolicy)
    scheduler: SchedulerPolicy = Field(default_factory=SchedulerPolicy)
    patrol: PatrolOperationsPolicy = Field(default_factory=PatrolOperationsPolicy)
    approval: ApprovalOperationsPolicy = Field(default_factory=ApprovalOperationsPolicy)
    delegation: DelegationOperationsPolicy = Field(default_factory=DelegationOperationsPolicy)
    sandbox: SandboxOperationsPolicy = Field(default_factory=SandboxOperationsPolicy)
    resource_gc: ResourceGcPolicy = Field(default_factory=ResourceGcPolicy)
    patrol_retention: PatrolRetentionPolicy = Field(default_factory=PatrolRetentionPolicy)
    source_access: SourceAccessPolicy = Field(default_factory=SourceAccessPolicy)
    kill_switch: KillSwitchPolicy = Field(default_factory=KillSwitchPolicy)
    egress_proxy: EgressProxyOperationsPolicy = Field(default_factory=EgressProxyOperationsPolicy)

    @model_validator(mode="after")
    def validate_egress_allowlist(self) -> "OperationsPolicy":
        # Only the allowlist mode turns url_allowlist into proxy configuration.
        if self.egress_proxy.mode != "allowlist":
            return self
        if len(self.source_access.url_allowlist) > MAX_EGRESS_ALLOWLIST_ENTRIES:
            raise ValueError(
                f"egress allowlist mode supports at most {MAX_EGRESS_ALLOWLIST_ENTRIES} "
                "source_access.url_allowlist entries"
            )
        for entry in self.source_access.url_allowlist:
            try:
                normalize_egress_domain(entry)
            except ValueError as exc:
                raise ValueError(
                    f"source_access.url_allowlist entry {entry!r} cannot be an egress "
                    f"allowlist host: {exc}"
                ) from exc
        return self


__all__ = [
    "ApprovalOperationsPolicy",
    "ChromiumSandboxMode",
    "DelegationOperationsPolicy",
    "EgressProxyMode",
    "EgressProxyOperationsPolicy",
    "KillSwitchPolicy",
    "OperationsPolicy",
    "PatrolAdmissionMode",
    "PatrolOperationsPolicy",
    "PatrolRemediationMode",
    "PatrolRetentionPolicy",
    "ResourceGcPolicy",
    "ResourceVersionGcPolicy",
    "SandboxOperationsPolicy",
    "SchedulerPolicy",
    "SourceAccessPolicy",
    "TrafficPolicy",
]
