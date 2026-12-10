import base64
import ipaddress
import re
from typing import Literal
from urllib.parse import quote_plus, urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

_DEFAULT_LOCAL_URI = "postgresql+asyncpg://postgres:postgres@localhost:5432/opencitadel"
_PLACEHOLDER_MARKERS = (
    "change-in-production",
    "change-me",
    "replace-with",
    "changeme",
)


def _looks_like_placeholder(value: str) -> bool:
    normalized = value.strip().lower()
    return any(marker in normalized for marker in _PLACEHOLDER_MARKERS)


# Integration-secret KEKs go through a single SHA-256 into a Fernet key (no
# stretching), so they must already be high-entropy key material: URL-safe
# base64 of at least 32 random bytes. Generate one with
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
KEK_GENERATION_HINT = 'python -c "import secrets; print(secrets.token_urlsafe(48))"'
_KEK_MATERIAL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
# KEK ids: lowercase letters, digits, '-' and '_', starting alphanumeric, at most
# 32 characters. A KEK (>= 43 characters, mixed case) can never pass as an id,
# so a swapped {key: id} map is rejected without the key ever being printed.
KEK_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
_KEK_ID = re.compile(KEK_ID_PATTERN)


# Evidence signing key ids (the evidence_signing_keys check constraint).
EVIDENCE_SIGNING_KEY_ID_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
_EVIDENCE_SIGNING_KEY_ID = re.compile(EVIDENCE_SIGNING_KEY_ID_PATTERN)
EVIDENCE_SIGNING_KEY_BYTES = 32


def evidence_signing_private_key(value: str) -> bytearray | None:
    """The raw Ed25519 private key of a base64 value; None when malformed.

    Never echoes the value. Returned as a ``bytearray`` so the caller can clear
    it once a signer is built (best effort, see ``evidence_signing_keyring``)."""
    try:
        raw = bytearray(base64.b64decode(value.strip(), validate=True))
    except ValueError:
        return None
    if len(raw) != EVIDENCE_SIGNING_KEY_BYTES:
        raw[:] = bytes(len(raw))
        return None
    return raw


def is_valid_kek_id(value: str) -> bool:
    return bool(_KEK_ID.fullmatch(value))


def kek_material_problem(value: str) -> str | None:
    """Why ``value`` is not acceptable KEK material (never echoes the value)."""
    if _looks_like_placeholder(value) or not _KEK_MATERIAL.fullmatch(value):
        return "must be URL-safe base64"
    body = value.rstrip("=")
    if len(body) % 4 == 1:
        return "must be URL-safe base64"
    raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    if len(raw) < 32:
        return "must encode at least 32 random bytes"
    classes = sum(
        any(test(char) for char in body) for test in (str.isupper, str.islower, str.isdigit)
    )
    # Encoded random bytes mix upper/lower/digits and spread over the alphabet;
    # words, repeated characters and hex strings do not. (A 48-byte key misses
    # a digit with probability ~2e-5; regenerate if rejected.)
    if classes < 3 or len(set(body)) < 20 or len(set(raw)) < 16:
        return "looks like a passphrase or pattern, not random bytes"
    return None


# RFC1918 private IPv4 ranges. The sandbox / Kubernetes pod network shares these
# ranges (docker-compose bridges land in 172.16/12, K8s pod CIDRs in 10/8), so a
# broad private CIDR in trusted_proxy_cidrs would let a compromised sandbox that
# dials the API directly forge X-Forwarded-For and poison the HMAC-signed audit
# actor_ip / bypass per-IP rate limiting. A real reverse proxy / ingress is a
# handful of exact hosts, so production must pin narrow CIDRs (>= /24, typically
# a /32). Loopback (127.0.0.0/8, ::1) and IPv6 are exempt from this check.
_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_MIN_TRUSTED_PROXY_PREFIXLEN = 24


def _is_overbroad_private_proxy_cidr(network: ipaddress._BaseNetwork) -> bool:
    """Return True for an RFC1918 IPv4 range wider than /24 (e.g. 10/8, /12, /16)."""
    if not isinstance(network, ipaddress.IPv4Network):
        return False
    if network.prefixlen >= _MIN_TRUSTED_PROXY_PREFIXLEN:
        return False
    return any(network.subnet_of(rfc1918) for rfc1918 in _RFC1918_NETWORKS)


class DeploymentSettings(BaseSettings):
    """Restart-bound process topology, connectivity, and secrets."""

    # Evaluation deployment ceilings. Administrator environment settings; restart-bound.
    evaluation_poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    evaluation_case_timeout_seconds: int = Field(default=1800, gt=0)
    evaluation_batch_timeout_seconds: int = Field(default=86400, gt=0)
    evaluation_subject_concurrency: int = Field(default=5, gt=0)
    evaluation_judge_concurrency: int = Field(default=2, gt=0)
    evaluation_execution_policy_revision: int = Field(default=1, gt=0)
    evaluation_execution_global_limit: int | None = Field(default=None, gt=0)
    evaluation_execution_user_limit: int | None = Field(default=None, gt=0)
    physical_budget_policy_revision: int = Field(default=1, gt=0)
    # Upper bound for one export acceptance transaction (capture of up to 100k runs).
    execution_export_accept_timeout_seconds: int = Field(default=30, gt=0)
    # Evidence package include_content: total bytes of sanitized bodies under
    # execution/content/; bodies beyond it are referenced only (content_truncated).
    evidence_max_content_bytes: int = Field(default=1_048_576, ge=0, le=64 * 1024 * 1024)
    # Evidence package anchoring (``anchor=true`` exports): a receipt over
    # sha256(manifest.json) from an RFC 3161 TSA or a transparency log. Failure
    # never blocks an export (manifest anchor status ``anchor_unavailable``).
    # ``rfc3161`` needs the optional ``anchor`` dependency group (fail-fast).
    evidence_anchor: Literal["none", "rfc3161", "transparency_log"] = "none"
    evidence_anchor_url: str = ""
    evidence_anchor_timeout_seconds: float = Field(default=10, gt=0, le=120)
    physical_global_concurrency: int | None = Field(default=None, gt=0)
    physical_user_concurrency: int | None = Field(default=None, gt=0)
    physical_provider_concurrency: int | None = Field(default=None, gt=0)
    evaluation_environment_concurrency: int = Field(default=2, gt=0)
    evaluation_environment_policy_revision: int = Field(default=1, gt=0)
    evaluation_environment_global_limit: int | None = Field(default=None, gt=0)
    evaluation_environment_user_limit: int | None = Field(default=None, gt=0)
    evaluation_acceptance_enabled: bool = False
    evaluation_budget_inventory_path: str = ""
    evaluation_test_inventory_path: str = ""
    # Versioned eval-gate thresholds (relative to api/), written before any run.
    eval_gate_thresholds_path: str = "evaluation_gate/eval-gate.yaml"
    evaluation_local_docker_enabled: bool = False
    evaluation_broker_journal_path: str = "/var/lib/opencitadel-evaluation/operations.sqlite"

    # 项目基础
    env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_format: str = "text"  # text | json
    # 跨域来源列表（逗号分隔）。空串与 "*" 的实际效果相同：因为携带凭据
    # (allow_credentials=True) 时通配符不合法，两者都会被折叠为“不放行任何
    # 跨域来源”（仅 nginx 同源访问）。需要跨域时必须显式列出来源。
    cors_origins: str = ""
    otel_enabled: bool = False
    otel_service_name: str = "opencitadel-api"
    otel_exporter_endpoint: str = ""
    # 内核 GenAI span 导出：是否在 execute_tool span 上携带脱敏预览。
    otel_capture_content: Literal["none", "redacted_preview"] = "none"
    # 投影重建时是否强制重新导出已导出过的 span（默认幂等跳过）。
    otel_reexport_on_rebuild: bool = False
    # Trace 查看器 URL 模板（如 https://jaeger/trace/{trace_id}），空串表示不提供链接。
    otel_trace_url_template: str = ""
    api_key_secret: str = "opencitadel-api-key-secret-change-in-production"
    api_key_secret_id: str = "primary"
    api_key_previous_secrets: dict[str, str] = Field(default_factory=dict)
    # 公共事件游标（SSE cursor）HMAC 密钥（K4-5，建议级）。留空时回退为
    # sha256(api_key_secret) 派生值（与历史部署行为一致）；显式配置后游标签名
    # 与 API key 加密的信任域分离。解码兼容双密钥（新配置值 + 派生回退值），
    # 用于运行期密钥轮换窗口内旧游标的平滑失效。
    public_cursor_secret: str = ""
    audit_signing_key: str = "opencitadel-audit-signing-key-change-in-production"
    audit_signing_key_id: str = "primary"
    audit_previous_signing_keys: dict[str, str] = Field(default_factory=dict)
    jwt_secret: str = "opencitadel-jwt-secret-change-in-production"
    jwt_previous_secrets: dict[str, str] = Field(default_factory=dict)
    # 集成凭据（integration_secrets）的部署级 KEK。production 必须配置（缺失即拒绝
    # 启动）；development/test 可留空，首次加解密集成凭据时报明确错误。轮换：
    # 新 KEK 设为 SECRETS_KEK/SECRETS_KEK_ID，旧 KEK 放入 SECRETS_PREVIOUS_KEKS
    # 直到 rotate_kek 完成全部重加密。
    secrets_kek: str = ""
    secrets_kek_id: str = "primary"
    secrets_previous_keks: dict[str, str] = Field(default_factory=dict)
    session_secret: str = "opencitadel-session-secret-change-in-production"
    # Signing secret for the database authorization context HMAC (the
    # `app.auth_signature` GUC validated by the RLS policies). Defaults to
    # session_secret when unset so existing deployments keep the exact same
    # behaviour, but can be configured independently to separate the
    # Starlette session-cookie trust domain from the DB authorization one.
    database_authorization_signing_secret: str = Field(
        default="",
        validation_alias=AliasChoices(
            "DATABASE_AUTHORIZATION_SIGNING_SECRET",
            "database_authorization_signing_secret",
        ),
    )
    sandbox_broker_url: str = ""
    sandbox_broker_token: str = ""
    # Deployment-wide secret seed used to derive per-sandbox data-plane bearer
    # tokens (HMAC(seed, sandbox_id)). Shared by api + execution-kernel so any
    # replica re-attaching to a sandbox computes the same token; it is never
    # injected into the untrusted sandbox container (only the derived token is).
    # Required and >=32 chars in production.
    sandbox_token_seed: str = ""
    # Bearer token the Ops Collector MCP server requires on its streamable-http
    # endpoint; the demo seed stamps it into the registered MCPServerRecord's
    # Authorization header. Empty means no header is injected (stdio / legacy).
    # The Actuator's token is NOT mirrored here: its Authorization header is
    # configured on the MCP Server registration (Settings -> Integrations), and
    # OPS_ACTUATOR_TOKEN belongs to the actuator server process itself.
    ops_collector_token: str = ""
    sandbox_driver: Literal["auto", "docker", "kubernetes"] = "auto"
    sandbox_address: str = ""
    sandbox_image: str = ""
    sandbox_name_prefix: str = ""
    sandbox_network: str = ""
    sandbox_labels: dict[str, str] = Field(default_factory=dict)
    sandbox_chrome_args: str = ""
    sandbox_https_proxy: str = ""
    sandbox_http_proxy: str = ""
    sandbox_no_proxy: str = ""
    sandbox_k8s_namespace: str = "default"
    sandbox_k8s_pod_label: str = "app=opencitadel-sandbox"
    # Docker driver container runtime (runc / sysbox-runc / runsc); empty keeps
    # the Docker daemon default. Restart-bound topology.
    sandbox_runtime: str = ""
    # Seed defaults for the Operations Policy sandbox runtime fields: used only
    # when the migration seeds the first policy head; the live policy rules after.
    sandbox_runtime_class_name: str = ""
    sandbox_runtime_class_user_namespaces: bool = False
    sandbox_chromium_sandbox: Literal["auto", "enabled", "disabled"] = "auto"
    # stdio MCP servers (P4 mcp-runner): by default each stdio integration runs
    # in its own hardened mcp-runner container (sandbox driver: Docker through
    # the sandbox broker, or a Kubernetes Pod) and the kernel connects over
    # streamable HTTP. true spawns the server inside the kernel process
    # instead: development only, logged as a warning on every connection.
    mcp_stdio_in_process: bool = False
    # Empty image = no runner launcher: stdio integrations then fail with
    # MCP_RUNNER_NOT_CONFIGURED (never silently in-process).
    mcp_runner_image: str = ""
    mcp_runner_name_prefix: str = "opencitadel-mcp-runner"
    # Docker network for runners (empty = SANDBOX_NETWORK); egress only via
    # the sandbox egress proxy (SANDBOX_HTTP(S)_PROXY).
    mcp_runner_network: str = ""
    # Docker runtime (runc / runsc / sysbox-runc) and Kubernetes RuntimeClass;
    # empty = SANDBOX_RUNTIME / SANDBOX_RUNTIME_CLASS_NAME.
    mcp_runner_runtime: str = ""
    mcp_runner_runtime_class_name: str = ""
    mcp_runner_memory_limit: str = Field(default="512m", pattern=r"^[1-9][0-9]*[kKmMgG]$")
    mcp_runner_cpu_limit: float = Field(default=0.5, ge=0.1, le=16)
    mcp_runner_pids_limit: int = Field(default=256, ge=16, le=32_768)
    # A runner no kernel session holds is stopped after this long (the runner
    # also exits by itself after this long without a client connection).
    mcp_runner_idle_seconds: int = Field(default=600, ge=30, le=86_400)
    mcp_runner_ready_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    # Concurrent HTTP sessions per runner (each kernel manager has its own runner).
    mcp_runner_max_sessions: int = Field(default=4, ge=1, le=64)
    # Kubernetes runner Pods: activeDeadlineSeconds backstop.
    mcp_runner_max_lifetime_seconds: int = Field(default=86_400, ge=600, le=604_800)
    # Runners one kernel process may hold at once; more → MCP_RUNNER_LIMIT_REACHED.
    mcp_runner_max_runners: int = Field(default=32, ge=1, le=1024)
    policy_head_refresh_interval_seconds: float = 5.0
    policy_max_staleness_seconds: float = 30.0
    # 三段式优雅关停的排水窗口（K2-3）：先停新 claim，再等在途 handler 自然完成
    # 至多这么多秒（覆盖典型模型调用时长），超时才 cancel。
    shutdown_timeout_seconds: float = Field(
        default=90.0,
        validation_alias=AliasChoices(
            "OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS",
            "shutdown_timeout_seconds",
        ),
    )
    # 8090/8091: bundled Ops Patrol Collector/Actuator (docker-compose.yml), the
    # only registered-MCP-server ports outside the plain HTTP/HTTPS defaults.
    outbound_allowed_ports: str = "80,443,8080,8443,8090,8091,11434"
    outbound_private_host_allowlist: str = ""
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    access_token_ttl_seconds: int = 900
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 30
    cookie_domain: str = ""
    # One public origin owns generated invitations and OAuth callbacks. Existing
    # explicit OAuth / cookie settings remain valid overrides.
    cookie_secure: bool | None = None
    oauth_redirect_base: str = ""
    frontend_base_url: str = "http://localhost:8088"
    google_client_id: str = ""
    google_client_secret: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""
    # Administrator seeding is opt-in. Deployment manifests and .env.example
    # configure the initial account explicitly; library/test startup remains
    # valid without silently assuming an identity whose password is unknown.
    bootstrap_admin_email: str = ""
    bootstrap_admin_password: str = ""
    # Fixture replay is a process-local test/demo mechanism, never a runtime
    # product capability and never allowed when ENV=production.
    patrol_fixture_replay_enabled: bool = False

    # 出站邮件（SMTP）：smtp_host 留空则邮件通知渠道不可用（优雅降级）
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True

    # 数据库连接（引导层，启动前必须可用）
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_db: str = "opencitadel"
    postgres_host: str = "localhost"
    sqlalchemy_database_uri: str = ""
    postgres_admin_user: str = "postgres"
    postgres_admin_password: str = ""
    sqlalchemy_migration_database_uri: str = ""
    sqlalchemy_echo: bool = False
    postgres_pool_size: int = Field(default=5, gt=0)
    postgres_max_overflow: int = Field(default=5, ge=0)
    postgres_pool_recycle_seconds: int = Field(default=1800, gt=0)

    # 执行内核批量/背压/轮询（P1-3）。
    # execution_activity_max_concurrency 是 ActivityWorker 每进程并发执行 claim
    # 的上限（Semaphore）。每个 claim 内含多次数据库连接 checkout，因此并发上限
    # 必须 <= 连接池有效容量（postgres_pool_size + postgres_max_overflow），否则
    # 高并发下会出现连接排队 / 死锁向量。保持默认 8 <= 10（5+5）。
    execution_activity_batch_size: int = Field(default=100, gt=0)
    execution_activity_max_concurrency: int = Field(default=8, gt=0)
    execution_idle_poll_seconds: float = Field(default=1.0, gt=0)
    # Activity 毒丸防护（K2-2）：单个 activity task 行被 claim 的总次数上限
    # （含租约过期后的重捞）。超限转 dead_lettered，不再被 claim；对应 Run 由
    # 活动超时 timer（FailActivity/ACTIVITY_TIMEOUT）兜底收敛。
    execution_activity_max_claim_attempts: int = 5
    # Inbox 毒丸防护（K2-5）：单条命令被 claim 的总次数上限，超限转 dead_lettered
    # 终态（不再投递），命令以 COMMAND_DEAD_LETTERED 拒绝码结算。
    execution_inbox_max_claim_attempts: int = 10
    # 执行队列生命周期（K2-5，D7）：调度器 leader tick 分批清理已完成的
    # inbox/outbox 行（默认 7 天）与 timer/activity 终态行（默认 30 天）。
    # activity 终态行仅在所属 Run 已终态后才可清理（活跃 Run 的决策水合依赖
    # decision_payload 列，这是硬约束）。0 = 关闭该队列的自动清理。
    execution_inbox_retention_days: int = 7
    # Dead-lettered inbox rows are operator diagnostics: kept longer than
    # settled rows, but not forever. 0 disables the purge.
    execution_inbox_dead_letter_retention_days: int = 30
    execution_outbox_retention_days: int = 7
    execution_timer_retention_days: int = 30
    execution_activity_retention_days: int = 30
    execution_queue_purge_batch_size: int = 500
    # Private execution originals: retained sessions/pins/unresolved effects override age.
    execution_object_retention_days: int = Field(default=30, ge=1)
    execution_object_orphan_hours: int = Field(default=24, ge=1)
    execution_object_gc_batch_size: int = Field(default=100, ge=1, le=1000)
    # 单个空间的活跃工作流硬上限，计入待处理命令；父子 Run 共用容量，
    # 直到组内所有 Run 终态才释放。超限返回 HTTP 429。0 = 不限制。
    execution_max_active_runs_per_scope: int = 200

    # 回收站保留期：软删的会话/知识库超期后由调度器 leader tick 自动物理清除
    # （每 tick 限一批，清除动作写审计）。0 = 关闭自动清理，仅保留手动 purge。
    recycle_bin_retention_days: int = 30
    recycle_bin_purge_batch_size: int = 100

    # Web 搜索提供方：searxng | tavily | bing_api | bing_html（默认，HTML 抓取，
    # 脆弱且可能被反爬）| none（不注册搜索工具）。API 型提供方失败显式报错，
    # 不会静默返回空结果。
    search_provider: str = "bing_html"
    search_endpoint: str = ""
    search_api_key: str = ""

    # Redis 连接
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str | None = None

    # 对象存储：cos（默认）或 minio
    storage_provider: Literal["cos", "minio"] = "cos"

    # 腾讯云 COS 密钥与桶
    cos_secret_id: str = ""
    cos_secret_key: str = ""
    cos_region: str = ""
    cos_scheme: str = "https"
    cos_bucket: str = ""
    cos_domain: str = ""

    # MinIO（STORAGE_PROVIDER=minio 时生效）
    minio_endpoint: str = "opencitadel-minio:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "opencitadel"
    minio_secure: bool = False
    minio_public_endpoint: str = ""

    # Prometheus 指标：metrics_token 为空表示 /api/metrics 关闭（404，fail-closed）；
    # execution_kernel_metrics_port 为 0 表示执行内核指标端口关闭。
    metrics_token: str = ""
    execution_kernel_metrics_port: int = 9108

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Validation errors must never echo secrets (KEKs, signing keys).
        hide_input_in_errors=True,
    )

    @field_validator("env", "storage_provider", "sandbox_driver", "evidence_anchor", mode="before")
    @classmethod
    def normalize_choice(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("cookie_secure", mode="before")
    @classmethod
    def empty_cookie_secure_uses_site_scheme(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("frontend_base_url")
    @classmethod
    def validate_public_origin(cls, value: str) -> str:
        origin = value.strip().rstrip("/")
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError:
            raise ValueError("frontend_base_url must be a valid HTTP(S) origin") from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(char.isspace() for char in origin)
            or any(not (char.isalnum() or char in ".-_:") for char in (parsed.hostname or ""))
            or parsed.path
            or parsed.query
            or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("frontend_base_url must be an HTTP(S) origin without a path")
        return origin

    @field_validator("secrets_kek")
    @classmethod
    def validate_secrets_kek(cls, value: str) -> str:
        # Empty is allowed outside production (clear error at first use).
        if value and (problem := kek_material_problem(value)):
            raise ValueError(
                f"secrets_kek (SECRETS_KEK) {problem}; generate it with {KEK_GENERATION_HINT}"
            )
        return value

    @field_validator("secrets_previous_keks")
    @classmethod
    def validate_secrets_previous_keks(cls, value: dict[str, str]) -> dict[str, str]:
        # Ids are checked before any is interpolated: a swapped map (key as id)
        # must never put a key into an error message.
        if not all(is_valid_kek_id(kek_id) for kek_id in value):
            raise ValueError(
                "secrets_previous_keks (SECRETS_PREVIOUS_KEKS) has an invalid kek id; ids are "
                "1-32 lowercase letters, digits, '-' or '_' (map {\"<id>\": \"<key>\"})"
            )
        for kek_id, kek in value.items():
            if problem := kek_material_problem(kek):
                raise ValueError(f"secrets_previous_keks[{kek_id}] {problem}")
        return value

    @field_validator("secrets_kek_id")
    @classmethod
    def validate_secrets_kek_id(cls, value: str) -> str:
        if not is_valid_kek_id(value):
            raise ValueError(
                "secrets_kek_id (SECRETS_KEK_ID) is an invalid kek id; ids are 1-32 lowercase "
                "letters, digits, '-' or '_'"
            )
        return value

    @model_validator(mode="after")
    def validate_evidence_anchor(self) -> "DeploymentSettings":
        url = self.evidence_anchor_url.strip()
        object.__setattr__(self, "evidence_anchor_url", url)
        if self.evidence_anchor != "none":
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(
                    "evidence_anchor_url (EVIDENCE_ANCHOR_URL) must be an absolute http(s) URL "
                    f"when EVIDENCE_ANCHOR={self.evidence_anchor}"
                )
        return self

    @model_validator(mode="after")
    def derive_sqlalchemy_database_uri(self) -> "DeploymentSettings":
        if self.cookie_secure is None:
            object.__setattr__(
                self, "cookie_secure", urlsplit(self.frontend_base_url).scheme == "https"
            )
        if not self.oauth_redirect_base.strip():
            object.__setattr__(
                self, "oauth_redirect_base", f"{self.frontend_base_url}/api/auth/oauth"
            )
        uri = (self.sqlalchemy_database_uri or "").strip()
        if not uri or uri == _DEFAULT_LOCAL_URI:
            user = quote_plus(self.postgres_user)
            password = quote_plus(self.postgres_password)
            object.__setattr__(
                self,
                "sqlalchemy_database_uri",
                f"postgresql+asyncpg://{user}:{password}@{self.postgres_host}:5432/{self.postgres_db}",
            )
        # The DB authorization signing secret falls back to session_secret when
        # not explicitly configured, so existing deployments (and the RLS values
        # seeded from `app.rls_signing_secret` = session_secret) keep working
        # unchanged. Record whether it was set explicitly for production checks.
        explicit_db_auth_signing_secret = (self.database_authorization_signing_secret or "").strip()
        if not explicit_db_auth_signing_secret:
            object.__setattr__(
                self,
                "database_authorization_signing_secret",
                self.session_secret,
            )
        if self.env.lower() == "production":
            insecure_values = {
                "api_key_secret": "opencitadel-api-key-secret-change-in-production",
                "jwt_secret": "opencitadel-jwt-secret-change-in-production",
                "session_secret": "opencitadel-session-secret-change-in-production",
            }
            for field, default in insecure_values.items():
                if getattr(self, field) == default:
                    raise ValueError(f"{field} must be changed in production")
            secret_fields = (
                "api_key_secret",
                "audit_signing_key",
                "jwt_secret",
                "session_secret",
            )
            for field in secret_fields:
                value = getattr(self, field)
                if len(value) < 32:
                    raise ValueError(f"{field} must contain at least 32 characters in production")
                if _looks_like_placeholder(value):
                    raise ValueError(f"{field} must not contain a placeholder value in production")
            secret_values = [getattr(self, field) for field in secret_fields]
            if len(set(secret_values)) != len(secret_values):
                raise ValueError(
                    "audit_signing_key, api_key_secret, jwt_secret, and "
                    "session_secret must be distinct in production"
                )
            # When the DB authorization signing secret is configured
            # independently (i.e. not falling back to session_secret) it must be
            # strong and, per the trust-domain split, distinct from the other
            # secrets. Left as a soft check: not enforcing distinctness when it
            # simply mirrors session_secret keeps the RLS default intact.
            if (
                explicit_db_auth_signing_secret
                and explicit_db_auth_signing_secret != self.session_secret
            ):
                if len(explicit_db_auth_signing_secret) < 32:
                    raise ValueError(
                        "database_authorization_signing_secret must contain at "
                        "least 32 characters in production"
                    )
                if _looks_like_placeholder(explicit_db_auth_signing_secret):
                    raise ValueError(
                        "database_authorization_signing_secret must not contain "
                        "a placeholder value in production"
                    )
                if explicit_db_auth_signing_secret in set(secret_values):
                    raise ValueError(
                        "database_authorization_signing_secret must be distinct "
                        "from the other secrets in production"
                    )
            if not self.api_key_secret_id.strip():
                raise ValueError("api_key_secret_id must be set in production")
            if not self.audit_signing_key_id.strip():
                raise ValueError("audit_signing_key_id must be set in production")
            if not self.secrets_kek:
                raise ValueError(
                    f"secrets_kek (SECRETS_KEK) is required in production; generate it with "
                    f"{KEK_GENERATION_HINT}"
                )
            if self.secrets_kek in set(secret_values):
                raise ValueError(
                    "secrets_kek must be distinct from the other secrets in production"
                )
            if not self.secrets_kek_id.strip():
                raise ValueError("secrets_kek_id must be set in production")
            if self.sandbox_broker_url and len(self.sandbox_broker_token) < 32:
                raise ValueError(
                    "sandbox_broker_token must contain at least 32 characters "
                    "when sandbox_broker_url is configured"
                )
            if self.sandbox_broker_url and _looks_like_placeholder(self.sandbox_broker_token):
                raise ValueError(
                    "sandbox_broker_token must not contain a placeholder value in production"
                )
            if len(self.sandbox_token_seed) < 32 or _looks_like_placeholder(
                self.sandbox_token_seed
            ):
                raise ValueError(
                    "sandbox_token_seed must contain at least 32 characters in production"
                )
            if not self.cookie_secure:
                raise ValueError("cookie_secure must be true in production")
            if self.bootstrap_admin_email.strip() and (
                len(self.bootstrap_admin_password) < 12
                or _looks_like_placeholder(self.bootstrap_admin_password)
            ):
                raise ValueError(
                    "bootstrap_admin_password must contain at least 12 characters in production"
                )
            try:
                database_password = make_url(self.sqlalchemy_database_uri).password or ""
            except (ArgumentError, ValueError):
                raise ValueError("sqlalchemy_database_uri must be a valid database URL") from None
            if (
                database_password == "postgres"
                or len(database_password) < 16
                or _looks_like_placeholder(database_password)
            ):
                raise ValueError(
                    "postgres_password must be changed and contain at least "
                    "16 characters in production"
                )
            if self.public_cursor_secret and (
                len(self.public_cursor_secret) < 32
                or _looks_like_placeholder(self.public_cursor_secret)
            ):
                raise ValueError(
                    "public_cursor_secret must contain at least 32 characters in production"
                )
            if (
                not self.redis_password
                or len(self.redis_password) < 16
                or _looks_like_placeholder(self.redis_password)
            ):
                raise ValueError("redis_password must contain at least 16 characters in production")
            # MinIO's bundled default credentials (minioadmin) are only safe for
            # the local profile; a production deployment that actually serves
            # objects from MinIO must supply real credentials. COS-backed
            # production (the default storage_provider) is unaffected.
            if self.storage_provider.strip().lower() == "minio":
                for field in ("minio_access_key", "minio_secret_key"):
                    value = getattr(self, field)
                    if not value or value == "minioadmin" or _looks_like_placeholder(value):
                        raise ValueError(
                            f"{field} must not use the default 'minioadmin' "
                            "credential in production"
                        )
        try:
            trusted_proxy_networks = [
                ipaddress.ip_network(value.strip(), strict=False)
                for value in self.trusted_proxy_cidrs.split(",")
                if value.strip()
            ]
        except ValueError as exc:
            raise ValueError("trusted_proxy_cidrs contains an invalid CIDR") from exc
        # In production, reject broad RFC1918 ranges: they overlap the sandbox /
        # pod network, so trusting them lets an untrusted sandbox spoof
        # X-Forwarded-For (poisoning the signed audit actor_ip and bypassing
        # per-IP rate limiting). Non-production envs keep broad defaults so local
        # / test / e2e setups behind docker bridges are not disrupted.
        if self.env.lower() == "production":
            overbroad = [
                str(network)
                for network in trusted_proxy_networks
                if _is_overbroad_private_proxy_cidr(network)
            ]
            if overbroad:
                raise ValueError(
                    "trusted_proxy_cidrs must not include broad private ranges "
                    f"({', '.join(overbroad)}) in production: the sandbox / pod "
                    "network shares these ranges, so a compromised sandbox could "
                    "forge X-Forwarded-For. Set trusted_proxy_cidrs to the exact "
                    "ingress / reverse-proxy address(es) (a /32 host, or a narrow "
                    "/24-or-longer subnet)."
                )
        try:
            ports = {
                int(value.strip())
                for value in self.outbound_allowed_ports.split(",")
                if value.strip()
            }
        except ValueError as exc:
            raise ValueError("outbound_allowed_ports must contain integers") from exc
        if not ports or any(port < 1 or port > 65535 for port in ports):
            raise ValueError("outbound_allowed_ports contains an invalid port")
        if self.policy_head_refresh_interval_seconds <= 0:
            raise ValueError("policy_head_refresh_interval_seconds must be positive")
        if self.shutdown_timeout_seconds <= 0:
            raise ValueError("shutdown_timeout_seconds must be positive")
        if self.policy_max_staleness_seconds <= self.policy_head_refresh_interval_seconds:
            raise ValueError(
                "policy_max_staleness_seconds must exceed policy_head_refresh_interval_seconds"
            )
        return self


def sqlalchemy_sync_database_uri(settings: DeploymentSettings) -> str:
    """Return sync SQLAlchemy URL (psycopg2) from bootstrap settings."""
    return settings.sqlalchemy_database_uri.replace("+asyncpg", "+psycopg2")


def sqlalchemy_sync_migration_database_uri(
    settings: DeploymentSettings,
) -> str:
    """Return the privileged DDL URL used only by Alembic."""
    explicit = settings.sqlalchemy_migration_database_uri.strip()
    if explicit:
        return explicit.replace("+asyncpg", "+psycopg2")
    admin_user = settings.postgres_admin_user.strip()
    admin_password = settings.postgres_admin_password
    if admin_user and admin_password:
        user = quote_plus(admin_user)
        password = quote_plus(admin_password)
        return (
            f"postgresql+psycopg2://{user}:{password}@"
            f"{settings.postgres_host}:5432/{settings.postgres_db}"
        )
    if settings.env.lower() == "production":
        raise ValueError("migration database credentials are required in production")
    return sqlalchemy_sync_database_uri(settings)


class EvidenceSigningSettings(BaseSettings):
    """API-only preset of the evidence manifest Ed25519 key (optional).

    Deliberately not part of ``DeploymentSettings``: only the API composition
    loads it, so kernel, evaluation and migration processes never read or decode
    the private key. Deploy it to the API alone (Helm ``evidenceSigning``; an
    API-only env file in compose). Both values or neither; the key is the
    standard base64 of a raw 32-byte Ed25519 private key. Without a preset the
    API generates the key and stores it encrypted under ``SECRETS_KEK``.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    evidence_signing_private_key_b64: SecretStr = SecretStr("")
    evidence_signing_key_id: str = ""

    @model_validator(mode="after")
    def validate_preset(self) -> "EvidenceSigningSettings":
        # Messages never carry the key (hide_input_in_errors covers the rest).
        private_key = self.evidence_signing_private_key_b64.get_secret_value()
        key_id = self.evidence_signing_key_id
        if bool(private_key) != bool(key_id):
            raise ValueError(
                "evidence_signing_private_key_b64 (EVIDENCE_SIGNING_PRIVATE_KEY_B64) and "
                "evidence_signing_key_id (EVIDENCE_SIGNING_KEY_ID) must be set together"
            )
        if key_id and not _EVIDENCE_SIGNING_KEY_ID.fullmatch(key_id):
            raise ValueError(
                "evidence_signing_key_id (EVIDENCE_SIGNING_KEY_ID) must be 1-64 lowercase "
                "letters, digits, '.', '-' or '_'"
            )
        if private_key:
            raw = evidence_signing_private_key(private_key)
            if raw is None:
                raise ValueError(
                    "evidence_signing_private_key_b64 (EVIDENCE_SIGNING_PRIVATE_KEY_B64) must be "
                    "the standard base64 of a 32-byte Ed25519 private key"
                )
            raw[:] = bytes(len(raw))
        return self


def load_evidence_signing_settings() -> EvidenceSigningSettings:
    """API composition only (see ``EvidenceSigningSettings``)."""
    return EvidenceSigningSettings()


def load_deployment_settings() -> DeploymentSettings:
    """Load and validate one independent restart-bound settings value."""
    return DeploymentSettings()
