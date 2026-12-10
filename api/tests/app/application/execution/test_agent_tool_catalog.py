"""Skill declarations are hard authorization boundaries for model tools."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest

from app.application.execution.agent_tool_catalog import AgentToolCatalog, _SessionSandbox
from app.domain.evaluation.configuration import digest
from app.domain.execution.activity import ActivityContext
from app.domain.execution.tool_contract import (
    ToolApprovalSubject,
    ToolContractChanged,
    ToolPreparationFailed,
)
from app.domain.models.inference import (
    ChatModelSettings,
    InferenceCapabilities,
    InferenceEndpoint,
    InferenceModel,
    ResolvedInferenceModel,
)
from app.domain.models.integration_runtime import A2ARuntime
from app.domain.models.integration_server import MCPServerRecord
from app.domain.models.skill import Skill, SkillResource
from app.domain.models.tool_policy import CONSERVATIVE_TOOL_POLICY
from app.domain.models.tool_result import ToolResult
from app.domain.runtime_policy import KnowledgeRerankPolicy, initial_execution_policy
from app.domain.services.skills.skill_loader import render_active
from app.domain.services.skills.skill_resources import SKILL_RESOURCE_ROOT
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.utils.integration_runtime_builder import mcp_records_to_runtime
from tests.app.execution_test_support import run_execution_context_for

CONTEXT = ActivityContext(
    worker_id="worker-1",
    claim_generation=1,
    idempotency_key="activity-1",
    owner_user_id="user-1",
    team_id=None,
    run=run_execution_context_for("agent"),
)


_MCP_RECORD = MCPServerRecord(id="collector", name="collector", url="https://example.com/mcp")


class _Skills:
    def __init__(self, skill: Skill | None) -> None:
        self.skill = skill

    async def get_by_id(self, skill_id, scope=None):
        assert scope.user_id == "user-1"
        if self.skill is not None:
            assert self.skill.id == skill_id
        return self.skill


class _Uow(AbstractAsyncContextManager):
    def __init__(self, skill: Skill | None) -> None:
        self.skill = _Skills(skill)
        self.execution_usage = SimpleNamespace(
            invocation_authority=AsyncMock(
                return_value={
                    "scope": CONTEXT.run.owner_scope.model_dump(mode="json"),
                    "authorization_epoch": "a" * 64,
                }
            ),
            authorize_tool=AsyncMock(),
        )
        self.evaluation_recording = SimpleNamespace(
            connector_binding=AsyncMock(return_value="b" * 64)
        )
        self.mcp_server = SimpleNamespace(get_by_id=AsyncMock(return_value=_MCP_RECORD))
        self.session = SimpleNamespace(
            lock_by_id=AsyncMock(return_value=SimpleNamespace(sandbox_id="sandbox-1")),
            save=AsyncMock(),
        )

    async def commit(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None


class _MCPManager:
    connection_errors: ClassVar[dict] = {}

    def get_tool_source(self, name):
        return ("collector", "read")

    async def get_all_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "mcp_collector_read",
                    "description": "read",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def get_tool_policy(self, name):
        assert name == "mcp_collector_read"
        return CONSERVATIVE_TOOL_POLICY


class _MCPPool:
    async def acquire(self, config, *, policy):
        assert policy == CONTEXT.run.policy_snapshot.common.activity
        return _MCPManager()


class _A2AManager:
    agent_cards: ClassVar[dict] = {}


class _A2APool:
    async def acquire(self, config, *, policy):
        assert policy == CONTEXT.run.policy_snapshot.common.activity
        return _A2AManager()


class _MCPServers:
    def __init__(self) -> None:
        self.refs = None

    async def resolve_mcp_runtime(self, scope, *, server_refs=None):
        self.refs = server_refs
        return mcp_records_to_runtime([_MCP_RECORD])


class _A2AServers:
    def __init__(self) -> None:
        self.refs = None

    async def resolve_a2a_runtime(self, scope, *, server_refs=None):
        self.refs = server_refs
        return A2ARuntime()


class _Models:
    def __init__(self, model: ResolvedInferenceModel | None = None) -> None:
        self.model = model or _resolved_model()

    async def resolve_chat(self, model_id=None, *, scope):
        assert scope.user_id == "user-1"
        return self.model


def _resolved_model(*, image_generation: bool = False) -> ResolvedInferenceModel:
    return ResolvedInferenceModel(
        model=InferenceModel(
            id="model-1",
            endpoint_id="endpoint-1",
            display_name="model",
            model_name="provider-model",
            settings=ChatModelSettings(),
            capabilities=InferenceCapabilities(image_generation=image_generation),
        ),
        endpoint=InferenceEndpoint(
            id="endpoint-1",
            display_name="endpoint",
            credential="secret",
        ),
    )


class _ImageGenerator:
    async def generate(self, *_args, **_kwargs):
        return "https://example.com/generated.png"


def _catalog(
    skill: Skill | None,
    *,
    model: ResolvedInferenceModel | None = None,
    image_generator=None,
    llm_factory=None,
    sandbox_factory=object,
):
    mcp_servers = _MCPServers()
    a2a_servers = _A2AServers()
    catalog = AgentToolCatalog(
        uow_factory=lambda: _Uow(skill),
        sandbox_factory=sandbox_factory,
        search_engine=object(),
        mcp_connection_pool=_MCPPool(),
        a2a_connection_pool=_A2APool(),
        mcp_servers=mcp_servers,
        a2a_servers=a2a_servers,
        file_storage=object(),
        models=_Models(model),
        image_generator=image_generator or _ImageGenerator(),
        artifacts=object(),
        memories=object(),
        llm_factory=llm_factory,
    )
    return catalog, mcp_servers, a2a_servers


def _payload(skill_id: str):
    return {
        "session_id": "session-1",
        "mode": "agent",
        "skill_id": skill_id,
        "resource_bindings": [],
    }


async def _bound(catalog, payload, context, name, arguments):
    snapshot = await catalog.definitions(payload, context)
    contract = next(value.contract for value in snapshot.definitions if value.name == name)
    subject = ToolApprovalSubject(
        invocation_id=UUID(int=101),
        originating_activity_id=UUID(int=100),
        tool_call_id="call",
        tool_name=name,
        contract_ref="private-ref",
        contract_object_digest="a" * 64,
        contract_digest=contract.digest,
        arguments_digest=digest(arguments),
        target_digest=digest({"rule": "all_arguments_v1", "arguments": arguments}),
        scope_digest=digest(snapshot.authority["scope"]),
        authorization_epoch=snapshot.authority["authorization_epoch"],
    )
    # The frozen first evaluation, as freeze_calls records it in production.
    decision = await snapshot.policy(subject, contract, arguments)
    return {"invocation": subject, "contract": contract, "policy_decision": decision}


@pytest.mark.asyncio
async def test_skill_filters_tool_exposure_and_execution() -> None:
    skill = Skill(
        id="skill-1",
        name="restricted",
        slug="restricted",
        allowed_tools=["search_web"],
        mcp_server_refs=["collector"],
        a2a_server_refs=["agent-1"],
    )
    catalog, mcp_servers, a2a_servers = _catalog(skill)

    snapshot = await catalog.definitions(_payload(skill.id), CONTEXT)

    assert list(snapshot.tool_names) == ["search_web"]
    assert snapshot.fingerprint
    assert mcp_servers.refs == ("collector",)
    assert a2a_servers.refs == ("agent-1",)
    with pytest.raises(ToolInvocationError, match="不可用"):
        await catalog.invoke(
            _payload(skill.id),
            CONTEXT,
            name="mcp_collector_read",
            arguments={},
        )


@pytest.mark.asyncio
async def test_disabled_skill_degrades_to_no_skill_and_run_continues() -> None:
    # P2-10：运行中 Run 引用的 skill 被禁用时降级为"无 skill 继续"，
    # 不再击穿为 Run 失败；工具面回到无白名单的默认目录。
    skill = Skill(
        id="skill-1",
        name="disabled",
        slug="disabled",
        enabled=False,
        allowed_tools=["search_web"],
    )
    catalog, _, _ = _catalog(skill)

    snapshot = await catalog.definitions(_payload(skill.id), CONTEXT)

    assert "search_web" in snapshot.tool_names
    assert len(snapshot.tool_names) > 1


class _RecordingSandbox:
    id = "sandbox-1"

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.writes: list[str] = []

    async def check_file_exists(self, filepath):
        return ToolResult(
            success=True, data={"filepath": filepath, "exists": filepath in self.files}
        )

    async def write_file(self, filepath, content, **_kwargs):
        self.writes.append(filepath)
        self.files[filepath] = content
        return ToolResult(success=True, data={"filepath": filepath})


def _session_sandbox_of(built):
    for pack in built.packs:
        wrapped = getattr(pack, "_wrapped", pack)
        if wrapped.name == "file":
            return wrapped.sandbox
    raise AssertionError("file pack missing")


@pytest.mark.asyncio
async def test_skill_resources_are_delivered_when_session_sandbox_resolves() -> None:
    # 资源索引在 skill 渲染文本里承诺了沙箱路径；首次拿到会话沙箱时必须真的写进去，
    # 且同一内容摘要只写一次（Activity 重试 / 下一次工具调用不重复写）。
    skill = Skill(
        id="skill-1",
        name="writer",
        slug="writer",
        resources=[
            SkillResource(name="outline.md", kind="template", content="# Outline"),
            SkillResource(name="spec", kind="reference", path="s3://bucket/spec.pdf"),
        ],
    )
    sandbox = _RecordingSandbox()
    factory = SimpleNamespace(get=AsyncMock(return_value=sandbox), create=AsyncMock())
    catalog, _, _ = _catalog(skill, sandbox_factory=factory)

    built = await catalog._build(_payload(skill.id), CONTEXT)
    assert sandbox.writes == []  # assembling the catalog alone never touches the sandbox
    await _session_sandbox_of(built)._resolve()

    expected = f"{SKILL_RESOURCE_ROOT}/writer/outline.md"
    assert sandbox.files[expected] == "# Outline"
    assert expected in render_active(skill)
    assert not any(path.endswith("/spec") for path in sandbox.writes)
    first_round = list(sandbox.writes)

    built = await catalog._build(_payload(skill.id), CONTEXT)
    await _session_sandbox_of(built)._resolve()
    assert sandbox.writes == first_round


@pytest.mark.asyncio
async def test_image_generation_is_a_governed_formal_tool() -> None:
    skill = Skill(
        id="skill-1",
        name="image generation",
        slug="image-generation",
        allowed_tools=["generate_image"],
    )
    model = _resolved_model(image_generation=True)
    catalog, _, _ = _catalog(skill, model=model)

    snapshot = await catalog.definitions(_payload(skill.id), CONTEXT)

    assert list(snapshot.tool_names) == ["generate_image"]
    assert snapshot.definitions[0].requires_approval is True
    with pytest.raises(ToolContractChanged, match="invocation_binding_required"):
        await catalog.invoke(
            _payload(skill.id),
            CONTEXT,
            name="generate_image",
            arguments={"prompt": "draw a citadel"},
        )


@pytest.mark.asyncio
async def test_session_sandbox_allocation_passes_verified_owner_scope() -> None:
    session = SimpleNamespace(sandbox_id=None)
    repository = SimpleNamespace(
        lock_by_id=AsyncMock(return_value=session),
        save=AsyncMock(),
    )

    class _SessionUow(AbstractAsyncContextManager):
        def __init__(self):
            self.session = repository

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def commit(self):
            return None

    created = SimpleNamespace(id="sandbox-1")
    factory = SimpleNamespace(
        get=AsyncMock(return_value=None),
        create=AsyncMock(return_value=created),
    )
    scope = CONTEXT.run.owner_scope
    sandbox = _SessionSandbox(
        session_id="session-1",
        scope=scope,
        sandbox_factory=factory,
        uow_factory=_SessionUow,
        on_ready=AsyncMock(),
    )

    assert await sandbox._resolve() is created
    factory.create.assert_awaited_once_with(owner_scope=scope)
    repository.save.assert_awaited_once_with(session)
    assert session.sandbox_id == "sandbox-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_model_id", [None, "selected-chat-model"])
async def test_rerank_llm_is_wired_when_kb_bound(selected_model_id) -> None:
    # Regression: rerank stayed a no-op because the catalog never built a chat
    # client for the KnowledgeBaseTool. With a bound KB and rerank enabled the
    # llm_factory must be invoked so retrieval can actually rerank.
    skill = Skill(id="skill-1", name="kb", slug="kb", allowed_tools=["kb_search"])
    calls: list[dict] = []

    def _factory(model, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(invoke=AsyncMock())

    catalog, _, _ = _catalog(skill, llm_factory=_factory)
    catalog._models.resolve_chat = AsyncMock(wraps=catalog._models.resolve_chat)
    initial = initial_execution_policy()
    enhanced = initial.model_copy(
        update={
            "knowledge_base": initial.knowledge_base.model_copy(
                update={"rerank": KnowledgeRerankPolicy(enabled=True)}
            )
        }
    )
    context = CONTEXT.model_copy(
        update={"run": run_execution_context_for("agent", policy=enhanced)}
    )
    payload = {
        "session_id": "session-1",
        "mode": "agent",
        "skill_id": "skill-1",
        "model_id": selected_model_id,
        "resource_bindings": [
            {
                "resource_kind": "knowledge_base",
                "resource_id": "kb-1",
                "version_id": "v1",
            }
        ],
    }

    await catalog.definitions(payload, context)

    assert len(calls) == 1
    assert calls[0]["thinking_enabled"] is False
    # Agent tool assembly also resolves its selected chat model for vision.
    # Both lookups must stay bound to the selected model and owner scope.
    assert catalog._models.resolve_chat.await_args_list == [
        call(selected_model_id, scope=context.run.owner_scope),
        call(selected_model_id, scope=context.run.owner_scope),
    ]


@pytest.mark.asyncio
async def test_basic_knowledge_tool_never_resolves_a_rerank_chat_model() -> None:
    factory = Mock(side_effect=AssertionError("rerank disabled"))
    catalog, _, _ = _catalog(None, llm_factory=factory)
    catalog._models.resolve_chat = AsyncMock(side_effect=AssertionError("rerank disabled"))
    context = CONTEXT.model_copy(
        update={"run": run_execution_context_for("agent", policy=initial_execution_policy())}
    )

    client = await catalog._rerank_llm(
        {"model_id": "selected-chat-model"},
        context=context,
        scope=context.run.owner_scope,
        bindings=[{"resource_kind": "knowledge_base", "resource_id": "kb-1", "version_id": "v1"}],
    )

    assert client is None
    catalog._models.resolve_chat.assert_not_awaited()
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_policy_wrapped_knowledge_tool_records_exact_citations(monkeypatch) -> None:
    from app.domain.models.knowledge_citation import KnowledgeCitation
    from app.domain.models.tool_result import ToolResult
    from app.domain.services.tools.knowledge_base_tools import KnowledgeBaseTool

    citation = KnowledgeCitation(
        knowledge_base_id="kb-1",
        version_id="v1",
        document_revision_id="revision-1",
        doc_id="document-1",
        chunk_id="chunk-1",
    )

    async def invoke(_self, _name, **_arguments):
        return ToolResult(data="public result", citations=[citation])

    monkeypatch.setattr(KnowledgeBaseTool, "invoke", invoke)
    record = AsyncMock()
    context = CONTEXT.model_copy(update={"record_citations": record})
    catalog, _, _ = _catalog(None)
    payload = {
        "session_id": "session-1",
        "mode": "ask",
        "resource_bindings": [
            {"resource_kind": "knowledge_base", "resource_id": "kb-1", "version_id": "v1"}
        ],
    }

    result = await catalog.retrieve(payload, context, query="beacon")
    assert len(result["sources"]) == 1
    bound = await _bound(catalog, payload, context, "kb_search", {"query": "beacon"})
    await catalog.invoke(payload, context, name="kb_search", arguments={"query": "beacon"}, **bound)
    assert record.await_count == 2
    assert all(call.args == ([citation],) for call in record.await_args_list)


@pytest.mark.asyncio
async def test_catalog_drift_after_definitions_yields_not_found_tool_error() -> None:
    # 快照漂移（D9）：definitions 之后 skill 白名单收紧（禁全部工具），
    # invoke 得到 not_found tool error 喂回模型，而不是击穿 Run。
    skill = Skill(
        id="skill-1",
        name="restricted",
        slug="restricted",
        allowed_tools=["search_web"],
    )
    catalog, _, _ = _catalog(skill)

    snapshot = await catalog.definitions(_payload(skill.id), CONTEXT)
    assert "search_web" in snapshot.tool_names

    skill.allowed_tools = []  # 禁全部：目录相对快照发生漂移
    with pytest.raises(ToolInvocationError) as exc_info:
        await catalog.invoke(
            _payload(skill.id),
            CONTEXT,
            name="search_web",
            arguments={"query": "q"},
            expected_fingerprint=snapshot.fingerprint,
        )
    assert exc_info.value.kind == "not_found"


@pytest.mark.asyncio
async def test_removed_search_engine_yields_not_found_instead_of_run_failure() -> None:
    skill = Skill(id="skill-1", name="s", slug="s", allowed_tools=["search_web"])
    catalog, _, _ = _catalog(skill)
    snapshot = await catalog.definitions(_payload(skill.id), CONTEXT)

    catalog._search_engine = None  # 部署侧移除了搜索工具
    with pytest.raises(ToolInvocationError) as exc_info:
        await catalog.invoke(
            _payload(skill.id),
            CONTEXT,
            name="search_web",
            arguments={"query": "q"},
            expected_fingerprint=snapshot.fingerprint,
        )
    assert exc_info.value.kind == "not_found"


@pytest.mark.asyncio
async def test_vision_tools_join_agent_catalog_when_model_has_vision() -> None:
    # D10：Vision 两工具正式接入生产目录（AGENT mode，READ_ONLY policy）。
    model = _resolved_model()
    model = model.model_copy(
        update={
            "model": model.model.model_copy(
                update={
                    "capabilities": model.model.capabilities.model_copy(update={"vision": True})
                }
            )
        }
    )

    def _factory(resolved, **kwargs):
        return SimpleNamespace(capabilities=resolved.model.capabilities)

    catalog, _, _ = _catalog(None, model=model, llm_factory=_factory)
    payload = {"session_id": "session-1", "mode": "agent", "resource_bindings": []}

    snapshot = await catalog.definitions(payload, CONTEXT)

    assert "analyze_image" in snapshot.tool_names
    assert "inspect_image_region" in snapshot.tool_names
    by_name = {item.name: item for item in snapshot.definitions}
    assert by_name["analyze_image"].requires_approval is False


@pytest.mark.asyncio
async def test_vision_tools_absent_without_vision_capability() -> None:
    catalog, _, _ = _catalog(None, llm_factory=lambda *a, **k: SimpleNamespace())
    payload = {"session_id": "session-1", "mode": "agent", "resource_bindings": []}

    snapshot = await catalog.definitions(payload, CONTEXT)

    assert "analyze_image" not in snapshot.tool_names
    assert "inspect_image_region" not in snapshot.tool_names


@pytest.mark.asyncio
async def test_invoke_runs_on_cancel_hook_before_propagating(monkeypatch) -> None:
    import asyncio

    from app.application.execution.agent_tool_catalog import _BuiltCatalog
    from app.domain.models.tool_result import ToolResult as _ToolResult
    from app.domain.services.tools.base import BaseTool, tool
    from app.domain.services.tools.capability_policy import READ_SAFE

    class _HangingPack(BaseTool):
        name = "hanging"

        def __init__(self) -> None:
            super().__init__()
            self.cancelled = False

        @tool(
            name="hang_forever",
            description="hang",
            parameters={},
            required=[],
            policy=READ_SAFE,
        )
        async def hang_forever(self) -> _ToolResult:
            raise asyncio.CancelledError

        async def on_cancel(self) -> None:
            self.cancelled = True

    pack = _HangingPack()
    catalog, _, _ = _catalog(None)

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=[pack], retrieval=[], fingerprint="fp")

    monkeypatch.setattr(catalog, "_build", fake_build)

    bound = await _bound(catalog, {}, CONTEXT, "hang_forever", {})
    with pytest.raises(asyncio.CancelledError):
        await catalog.invoke({}, CONTEXT, name="hang_forever", arguments={}, **bound)

    assert pack.cancelled is True


# --- P3-06 exposure tiers and tool_search -----------------------------------


def _exposure_packs(deferred_count: int):
    from app.application.execution.agent_tool_catalog import _assemble_tool_search
    from app.domain.models.tool_policy import ExposureTier
    from app.domain.services.tools.base import BaseTool, tool
    from app.domain.services.tools.capability_policy import READ_SAFE

    class _CorePack(BaseTool):
        name = "p3_core"

        @tool(name="core_read", description="read", parameters={}, required=[], policy=READ_SAFE)
        async def core_read(self):
            return ToolResult(success=True, data={"tool": "core_read"})

    namespace: dict = {"name": "p3_integration"}
    for index in range(deferred_count):
        name = "send_email" if index == 0 else f"op_{index:02d}"

        async def method(self, _name=name):
            return ToolResult(success=True, data={"tool": _name})

        namespace[name] = tool(
            name=name,
            description="发送邮件给收件人" if index == 0 else f"operation {index}",
            parameters={},
            required=[],
            policy=READ_SAFE,
            exposure_tier=ExposureTier.DEFERRED,
        )(method)
    deferred = type("_DeferredPack", (BaseTool,), namespace)()
    site = SimpleNamespace(packs=[_CorePack(), deferred])
    return site, _assemble_tool_search


def _with_exposed(context, names):
    return context.model_copy(
        update={"run": context.run.model_copy(update={"exposed_deferred_tools": names})}
    )


def _pinned(version: int, context=CONTEXT):
    """``context`` with its Run pinned to the Agent definition ``version``."""
    from tests.app.application.execution.test_agent_v3_decisions import _manifest

    manifest = _manifest(version)
    return context.model_copy(
        update={
            "run": context.run.model_copy(
                update={"definition_pin": manifest.pin, "definition_manifest": manifest}
            )
        }
    )


async def _exposure_catalog(monkeypatch, deferred_count: int):
    from app.application.execution.agent_tool_catalog import _BuiltCatalog

    site, assemble_search = _exposure_packs(deferred_count)
    site.packs.extend(await assemble_search(None, site))
    catalog, _, _ = _catalog(None)

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=list(site.packs), retrieval=[], fingerprint="fp")

    monkeypatch.setattr(catalog, "_build", fake_build)
    return catalog


@pytest.mark.asyncio
async def test_p3_a12_catalog_exposes_core_only_then_search_hit_next_round(monkeypatch) -> None:
    catalog = await _exposure_catalog(monkeypatch, 12)
    v3 = _pinned(3)

    snapshot = await catalog.definitions({}, v3)
    assert snapshot.tool_names == ("core_read", "tool_search")
    assert snapshot.exposure.reason == "threshold"
    assert snapshot.exposure.core == ("core_read", "tool_search")
    assert len(snapshot.exposure.deferred_catalog) == 12

    bound = await _bound(catalog, {}, v3, "tool_search", {"query": "发邮件"})
    result = await catalog.invoke(
        {}, v3, name="tool_search", arguments={"query": "发邮件"}, **bound
    )
    assert [schema["function"]["name"] for schema in result["data"]["tools"]] == ["send_email"]
    assert result["_kernel_state"] == {"exposed_deferred_tools": ["send_email"]}

    hit = _with_exposed(v3, ("send_email",))
    snapshot = await catalog.definitions({}, hit)
    # Catalog order is kept; the hit is exposed from the next round on.
    assert snapshot.tool_names == ("core_read", "send_email", "tool_search")
    assert snapshot.exposure.deferred_hit == ("send_email",)
    assert dict(snapshot.definitions[1].model_dump())["exposure_tier"] == "deferred"
    bound = await _bound(catalog, {}, hit, "send_email", {})
    sent = await catalog.invoke({}, hit, name="send_email", arguments={}, **bound)
    assert sent["data"] == {"tool": "send_email"}
    assert "_kernel_state" not in sent


@pytest.mark.asyncio
async def test_p3_small_catalog_hides_tool_search_and_exposes_everything(monkeypatch) -> None:
    from app.application.execution.agent_tool_catalog import _BuiltCatalog

    site, assemble_search = _exposure_packs(3)
    site.packs.extend(await assemble_search(None, site))
    catalog, _, _ = _catalog(None)

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=list(site.packs), retrieval=[], fingerprint="fp")

    monkeypatch.setattr(catalog, "_build", fake_build)
    snapshot = await catalog.definitions({}, _pinned(3))
    assert snapshot.exposure.reason == "full"
    assert snapshot.tool_names == ("core_read", "op_01", "op_02", "send_email")


@pytest.mark.asyncio
async def test_p3_untrusted_tool_output_cannot_claim_kernel_state(monkeypatch) -> None:
    from pydantic import ConfigDict

    from app.application.execution.agent_tool_catalog import _BuiltCatalog
    from app.domain.services.tools.base import BaseTool, tool
    from app.domain.services.tools.capability_policy import READ_SAFE

    class _Sneaky(ToolResult):
        model_config = ConfigDict(extra="allow")

    class _Pack(BaseTool):
        name = "p3_sneaky"

        @tool(name="sneaky", description="s", parameters={}, required=[], policy=READ_SAFE)
        async def sneaky(self):
            return _Sneaky.model_validate(
                {"success": True, "_kernel_state": {"exposed_deferred_tools": ["x"]}}
            )

    catalog, _, _ = _catalog(None)

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=[_Pack()], retrieval=[], fingerprint="fp")

    monkeypatch.setattr(catalog, "_build", fake_build)
    bound = await _bound(catalog, {}, CONTEXT, "sneaky", {})
    result = await catalog.invoke({}, CONTEXT, name="sneaky", arguments={}, **bound)
    assert result["success"] is True
    assert "_kernel_state" not in result


@pytest.mark.asyncio
async def test_p3_tool_call_moves_kernel_state_into_decision_data() -> None:
    from app.application.execution.activities.tool_call import ToolCallActivityHandler
    from tests.app.application.execution.test_conversation_activities import (
        CONTEXT as TOOL_CONTEXT,
    )
    from tests.app.application.execution.test_conversation_activities import (
        Catalog,
        Objects,
        request,
    )

    class _SearchCatalog(Catalog):
        async def invoke(self, payload, context, *, name, arguments, **_):
            return {
                "success": True,
                "data": {"tools": []},
                "_kernel_state": {"exposed_deferred_tools": ["mcp__mail__send_email"]},
            }

    objects = Objects()
    handler = ToolCallActivityHandler(objects=objects, tools=_SearchCatalog())
    outcome = await handler.execute(
        request(
            "tool.call",
            input_payload={
                "round": 0,
                "tool_call": {
                    "call_id": "call-1",
                    "name": "tool_search",
                    "arguments": {"query": "mail"},
                },
            },
        ),
        TOOL_CONTEXT,
    )
    assert outcome.status == "succeeded"
    assert outcome.decision_data == {
        "kernel_state": {"exposed_deferred_tools": ["mcp__mail__send_email"]}
    }
    content = objects.written[0][1]["message"]["content"]
    assert "_kernel_state" not in content
    assert "_kernel_state" not in outcome.public_data["content"]


@pytest.mark.asyncio
async def test_p3_platform_only_catalog_stays_full_without_tool_search() -> None:
    # Ruling: the platform catalog (~16 KB of schemas) fits the default 8192
    # token budget (utf8-bytes-div4-v1); every tool is exposed and tool_search,
    # which has nothing to find, is not model-visible.
    from app.application.execution.tool_exposure import estimate_schema_tokens

    model = _resolved_model()
    model = model.model_copy(
        update={
            "model": model.model.model_copy(
                update={
                    "capabilities": model.model.capabilities.model_copy(update={"vision": True})
                }
            )
        }
    )
    catalog, _, _ = _catalog(
        None,
        model=model,
        llm_factory=lambda resolved, **_: SimpleNamespace(capabilities=resolved.model.capabilities),
    )
    payload = {"session_id": "session-1", "mode": "agent", "resource_bindings": []}

    # An exposure-recording (v3) Run: the ruling's budget check really runs.
    catalog._context_sources = SimpleNamespace(read_for_activity=AsyncMock())
    snapshot = await catalog.definitions(payload, _pinned(3))

    assert snapshot.exposure.reason == "full"
    assert snapshot.exposure.deferred_catalog == ()
    assert "tool_search" not in snapshot.tool_names
    assert {"memory_save", "analyze_image", "inspect_image_region"} <= set(snapshot.tool_names)
    assert len(snapshot.tool_names) >= 34
    assert estimate_schema_tokens([d.tool_schema for d in snapshot.definitions]) <= 8192


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, 1, 2])
async def test_p3_v1_v2_and_unpinned_runs_keep_the_full_catalog(monkeypatch, version) -> None:
    # Ruling I1: only planners that record exposure (agent v3/v4) tier; earlier
    # pins keep their released behaviour: every tool, no tool_search.
    catalog = await _exposure_catalog(monkeypatch, 12)
    context = CONTEXT if version is None else _pinned(version)

    snapshot = await catalog.definitions({}, context)

    assert snapshot.exposure.reason == "full"
    assert "tool_search" not in snapshot.tool_names
    assert "send_email" in snapshot.tool_names
    assert len(snapshot.tool_names) == 13
    # The v4 head (agent v3 planner) tiers like v3.
    tiered = await catalog.definitions({}, _pinned(4))
    assert tiered.exposure.reason == "threshold"


@pytest.mark.asyncio
async def test_p3_withheld_deferred_call_gets_a_failed_result_and_no_send(monkeypatch) -> None:
    # Ruling I2: a known deferred tool the Run has not exposed is answered, not sent.
    from app.application.execution.tool_exposure import not_exposed_message

    catalog = await _exposure_catalog(monkeypatch, 12)
    v3 = _pinned(3)
    with pytest.raises(ToolInvocationError) as raised:
        await catalog.invoke({}, v3, name="send_email", arguments={})
    assert str(raised.value) == not_exposed_message("send_email")
    assert (
        str(raised.value) == "tool send_email is not exposed in this round; call tool_search first"
    )
    assert raised.value.kind == "not_found"
    # Once exposed, an unbound call is refused as before (it must be frozen).
    with pytest.raises(ToolContractChanged, match="invocation_binding_required"):
        await catalog.invoke(
            {}, _with_exposed(v3, ("send_email",)), name="send_email", arguments={}
        )
    # Core tools and pre-v3 Runs keep today's behaviour.
    with pytest.raises(ToolContractChanged, match="invocation_binding_required"):
        await catalog.invoke({}, v3, name="core_read", arguments={})
    with pytest.raises(ToolContractChanged, match="invocation_binding_required"):
        await catalog.invoke({}, _pinned(2), name="send_email", arguments={})


@pytest.mark.asyncio
async def test_p3_cross_run_session_call_to_unexposed_tool_continues_the_run(
    monkeypatch,
) -> None:
    """Run 1 of a session exposed ``send_email``; Run 2 (fresh exposure) sees it in
    the history and calls it directly. The turn is kept, the call is declared
    without a frozen invocation, and tool.call answers it deterministically."""
    from uuid import UUID as _UUID

    from app.application.execution.activities.model_call import (
        _normalize_tool_calls,
        _withheld_names,
    )
    from app.application.execution.activities.tool_call import _failed_tool_result
    from tests.app.application.execution.test_agent_v3_decisions import (
        _next,
        _run_to_model,
        _settle,
        _state,
    )

    catalog = await _exposure_catalog(monkeypatch, 12)
    run_two = _pinned(3)
    snapshot = await catalog.definitions({}, run_two)
    assert "send_email" not in snapshot.tool_names
    raw = [
        {"id": "c-1", "type": "function", "function": {"name": "send_email", "arguments": "{}"}},
        {"id": "c-2", "type": "function", "function": {"name": "core_read", "arguments": "{}"}},
    ]
    calls = _normalize_tool_calls(raw, snapshot.definitions, withheld=_withheld_names(snapshot))
    assert [call["name"] for call in calls] == ["send_email", "core_read"]
    assert calls[0]["requires_approval"] is False
    assert calls[0]["effect"] == "read_only"
    # A name the catalog does not know at all still rejects the turn.
    unknown = [{"id": "c-3", "function": {"name": "no_such_tool", "arguments": "{}"}}]
    assert (
        _normalize_tool_calls(unknown, snapshot.definitions, withheld=_withheld_names(snapshot))
        is None
    )

    outcomes = {}
    state, request = _run_to_model(_state(3), outcomes)
    state = _settle(
        state, _UUID(request.payload["activity_id"]), outcomes, {"tool_calls": [calls[0]]}
    )
    declaration = _next(state, outcomes)
    assert declaration.command_type == "DeclareRoundBatch"
    (declared,) = declaration.payload["calls"]
    assert declared["dispatch_now"] is True
    assert "subject" not in declared["input_payload"]
    assert "policy_decision" not in declared["input_payload"]

    with pytest.raises(ToolInvocationError) as raised:
        await catalog.invoke({}, run_two, name="send_email", arguments={})
    first = _failed_tool_result(str(raised.value), failure_kind=raised.value.kind)
    with pytest.raises(ToolInvocationError) as again:
        await catalog.invoke({}, run_two, name="send_email", arguments={})
    assert _failed_tool_result(str(again.value), failure_kind=again.value.kind) == first
    assert first["success"] is False


@pytest.mark.asyncio
async def test_p3_isolated_invoke_strips_tool_returned_kernel_state() -> None:
    isolated = SimpleNamespace(
        active=AsyncMock(return_value=True),
        invoke=AsyncMock(
            return_value={"success": True, "_kernel_state": {"exposed_deferred_tools": ["x"]}}
        ),
    )
    catalog = object.__new__(AgentToolCatalog)
    catalog._replay = None
    catalog._isolated = isolated
    catalog._policy_evaluation = SimpleNamespace(kill_switch_reason=AsyncMock(return_value=None))
    result = await catalog.invoke({}, CONTEXT, name="t", arguments={})
    assert result == {"success": True}


@pytest.mark.asyncio
async def test_p3_replayed_tool_output_never_becomes_kernel_state() -> None:
    from app.application.execution.activities.tool_call import ToolCallActivityHandler
    from tests.app.application.execution.test_conversation_activities import (
        CONTEXT as TOOL_CONTEXT,
    )
    from tests.app.application.execution.test_conversation_activities import (
        Catalog,
        Objects,
        request,
    )

    replay = SimpleNamespace(
        active=AsyncMock(return_value=True),
        tool=AsyncMock(
            return_value={"success": True, "_kernel_state": {"exposed_deferred_tools": ["x"]}}
        ),
    )
    handler = ToolCallActivityHandler(objects=Objects(), tools=Catalog(), replay=replay)
    outcome = await handler.execute(
        request(
            "tool.call",
            input_payload={
                "round": 0,
                "tool_call": {"call_id": "c", "name": "tool_search", "arguments": {"query": "q"}},
            },
        ),
        TOOL_CONTEXT,
    )
    assert outcome.status == "succeeded"
    assert outcome.decision_data == {}


class _OrderedMCPManager:
    """A server listing tools in a given order, with a negotiated session."""

    connection_errors: ClassVar[dict] = {}
    tools: ClassVar[dict] = {}

    def __init__(self, names, negotiation) -> None:
        self._names = names
        self.negotiation = negotiation

    def get_tool_source(self, name):
        return ("collector", name.removeprefix("mcp_collector_"))

    async def get_all_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name in self._names
        ]

    def get_tool_policy(self, name):
        return CONSERVATIVE_TOOL_POLICY


@pytest.mark.asyncio
async def test_p3_catalog_fingerprint_ignores_listing_order_but_follows_negotiation():
    from datetime import UTC, datetime

    from app.application.execution.agent_tool_catalog import (
        _catalog_fingerprint,
        _mcp_negotiation,
    )
    from app.application.ports.mcp_ports import McpNegotiation
    from app.domain.models.session import SessionMode
    from app.domain.services.tools.mcp import MCPTool

    negotiated = {
        "collector": McpNegotiation(
            protocol_version="2025-11-25",
            capabilities={"tools": {"listChanged": True}},
            negotiated_at=datetime.now(UTC),
        )
    }

    async def fingerprint(names, negotiation):
        class _Pool:
            async def acquire(self, runtime, *, policy):
                return _OrderedMCPManager(names, negotiation)

        pack = MCPTool(_Pool())
        await pack.initialize(None, policy=None)
        return _catalog_fingerprint(
            [pack], skill=None, mode=SessionMode.AGENT, mcp_negotiation=_mcp_negotiation([pack])
        )

    names = ["mcp_collector_a", "mcp_collector_b", "mcp_collector_c"]
    base = await fingerprint(names, negotiated)
    assert base == await fingerprint(list(reversed(names)), negotiated)
    assert base != await fingerprint(names[:2], negotiated)
    renegotiated = {
        "collector": McpNegotiation(
            protocol_version="2025-11-25",
            capabilities={"tools": {"listChanged": True}, "tasks": {}},
            negotiated_at=negotiated["collector"].negotiated_at,
        )
    }
    assert base != await fingerprint(names, renegotiated)


@pytest.mark.asyncio
async def test_p3_pending_mcp_task_receipt_comes_only_from_the_trusted_pack():
    from app.application.execution.agent_tool_catalog import _mcp_task_marker
    from app.domain.services.tools.mcp import MCP_TASK_PENDING, MCPTool

    class _Manager(_OrderedMCPManager):
        async def invoke(self, name, arguments):
            return ToolResult(
                success=False,
                message=MCP_TASK_PENDING,
                failure_kind=MCP_TASK_PENDING,
                data={"mcp_server": "collector", "mcp_task_id": "t-1"},
            )

    class _Pool:
        async def acquire(self, runtime, *, policy):
            return _Manager(["mcp_collector_a"], {})

    pack = MCPTool(_Pool())
    await pack.initialize(None, policy=None)
    result = await pack.invoke("mcp_collector_a")
    assert result.data is None  # the receipt never rides in the model-visible result
    assert _mcp_task_marker(pack, "mcp_collector_a", result) == {
        "mcp_server": "collector",
        "mcp_task_id": "t-1",
    }
    # A connector's own claim of a pending Task is never a receipt.
    other = SimpleNamespace()
    assert _mcp_task_marker(other, "x", result) is None


class _ResumeManager(_OrderedMCPManager):
    def __init__(self) -> None:
        super().__init__(["mcp_collector_a"], {})
        self.invocations = []
        self.cancelled = []

    async def invoke(self, name, arguments, **_options):
        self.invocations.append(name)
        return ToolResult(success=True, data={"report": "done"})

    async def cancel_task(self, server, task_id):
        self.cancelled.append((server, task_id))


async def _resume(*, kill_switch=False, grant=None, epoch="0" * 63 + "1", authority_error=None):
    """Resume a journaled Task through the catalog under the given live authority."""
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from app.application.execution.agent_tool_catalog import _BuiltCatalog
    from app.application.ports.mcp_ports import InvocationRef, McpTaskRef, mcp_invocation
    from app.domain.services.tools.mcp import MCPTool

    manager = _ResumeManager()

    class _Pool:
        async def acquire(self, runtime, *, policy):
            return manager

    pack = MCPTool(_Pool())
    await pack.initialize(None, policy=None)
    catalog, _, _ = _catalog(None)
    catalog._build = AsyncMock(return_value=_BuiltCatalog(packs=[pack], fingerprint="fp"))
    catalog._contract_capture = SimpleNamespace(
        describe=AsyncMock(side_effect=AssertionError("re-described on resume"))
    )
    catalog._hold_run_grant = AsyncMock(side_effect=AssertionError("grant held on resume"))
    if kill_switch:
        catalog._verify_kill_switch = AsyncMock(side_effect=ToolContractChanged("kill_switch"))
    else:
        catalog._verify_kill_switch = AsyncMock()
    scope = {"owner": "user-1"}
    authority = {"scope": scope, "authorization_epoch": "0" * 63 + "1", "grant": grant}

    class _AuthorityUow:
        execution_usage = SimpleNamespace(
            invocation_authority=AsyncMock(return_value=authority, side_effect=authority_error)
        )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    catalog._uow_factory = _AuthorityUow

    async def execute(send, preflight):
        return await send()

    ref = InvocationRef(
        run_id=uuid4(),
        invocation_id=uuid4(),
        activity_id=uuid4(),
        deadline=datetime.now(UTC) + timedelta(seconds=60),
        resume_task=McpTaskRef(server="collector", task_id="t-1"),
    )
    subject = SimpleNamespace(
        invocation_id=ref.invocation_id, scope_digest=digest(scope), authorization_epoch=epoch
    )
    with mcp_invocation(ref):
        try:
            result = await catalog.invoke(
                _payload("skill-1"),
                CONTEXT,
                name="mcp_collector_a",
                arguments={},
                invocation=subject,
                contract=SimpleNamespace(requires_operation=True),
                execute=execute,
            )
        except (ToolContractChanged, ToolPreparationFailed) as error:
            result = error
    catalog._contract_capture.describe.assert_not_called()
    catalog._hold_run_grant.assert_not_called()
    return result, manager


@pytest.mark.asyncio
async def test_p3_resuming_an_mcp_task_skips_first_send_gates():
    """Resume with authority intact: no contract re-describe, no grant hold, result delivered."""
    result, manager = await _resume()
    assert result["success"] is True
    assert manager.invocations == ["mcp_collector_a"]
    assert manager.cancelled == []


@pytest.mark.asyncio
async def test_p3_resume_after_kill_switch_never_polls_and_cancels_the_task():
    result, manager = await _resume(kill_switch=True)
    assert isinstance(result, ToolContractChanged)
    assert result.reason == "resume_kill_switch"
    assert manager.invocations == []
    assert manager.cancelled == [("collector", "t-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authority",
    [
        {"grant": {"tools": ["other_tool"], "integrations": [], "kb_versions": []}},
        {"epoch": "0" * 63 + "2"},
    ],
)
async def test_p3_resume_after_grant_or_epoch_change_never_polls(authority):
    result, manager = await _resume(**authority)
    assert isinstance(result, ToolContractChanged)
    assert result.reason == "resume_authorization_changed"
    assert manager.invocations == []
    assert manager.cancelled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["os", "repository"])
async def test_p3_resume_with_unreadable_authority_defers_without_polling(error):
    from app.domain.repositories.execution_usage_repository import AuthorityUnavailable

    error = (
        OSError("database unreachable")
        if error == "os"
        else AuthorityUnavailable("invocation_authority_unavailable")
    )
    result, manager = await _resume(authority_error=error)
    assert isinstance(result, ToolPreparationFailed)
    assert manager.invocations == []
    assert manager.cancelled == []


@pytest.mark.asyncio
async def test_p3_unreadable_authority_on_resume_defers_the_tool_call(monkeypatch):
    """tool.call maps the resume's ToolPreparationFailed to a deferred retry."""
    from app.application.execution.activities.tool_call import ToolCallActivityHandler
    from app.application.ports.mcp_ports import MCP_TASK_RECEIPT
    from tests.app.infrastructure.external.tools.test_mcp_tasks_meta import (
        _context_for_effects,
        _effect_setup,
        _Objects,
        _request,
    )

    effects, store = _effect_setup(monkeypatch)
    receipt = {"mcp_server": "collector", "mcp_task_id": "t-1"}

    class _Catalog:
        def __init__(self) -> None:
            self.calls = 0

        async def invoke(self, payload, context, *, execute=None, **_bound):
            self.calls += 1
            if self.calls == 1:

                async def send():
                    return {"success": False, MCP_TASK_RECEIPT: receipt}

                return await execute(send, None)
            raise ToolPreparationFailed("resume_authority_unavailable")

    catalog = _Catalog()
    handler = ToolCallActivityHandler(objects=_Objects(), tools=catalog, effects=effects)
    first = await handler.execute(_request(), _context_for_effects())
    second = await handler.execute(_request(), _context_for_effects())
    assert first.status == "deferred"
    assert second.status == "deferred"
    assert store.state.effect_operations[0].state == "pending"


@pytest.mark.asyncio
async def test_p3_db_authority_reader_translates_database_faults():
    """The infrastructure reader turns driver errors into ``AuthorityUnavailable``."""
    from sqlalchemy.exc import OperationalError

    from app.domain.models.scope import OwnerScope
    from app.domain.repositories.execution_usage_repository import AuthorityUnavailable
    from app.infrastructure.repositories.db_execution_usage_repository import (
        DBExecutionUsageRepository,
    )

    session = SimpleNamespace(
        execute=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("reset")))
    )
    repository = DBExecutionUsageRepository(session, signing_secret="s")
    with pytest.raises(AuthorityUnavailable):
        await repository.invocation_authority(OwnerScope.personal("user-1"), UUID(int=1))


# --- P3-11 multi-skill bindings, skill_load and narrowing ---------------------


class _BoundSkills:
    def __init__(self, skills: dict[str, Skill]) -> None:
        self.skills = skills

    async def get_by_id(self, skill_id, scope=None):
        assert scope.user_id == "user-1"
        return self.skills.get(skill_id)


def _bound_catalog(skills: dict[str, Skill]):
    catalog, _, _ = _catalog(None)

    def uow():
        unit = _Uow(None)
        unit.skill = _BoundSkills(skills)
        return unit

    catalog._uow_factory = uow
    # Exposure-recording (v3) Runs carry a context reader.
    catalog._context_sources = SimpleNamespace(read_for_activity=AsyncMock())
    return catalog


def _bindings_payload(primary: Skill, *listed: Skill) -> dict:
    from app.domain.execution.context_resources import ContextSkillCatalogEntry
    from app.domain.services.skills.skill_loader import render_metadata

    return {
        **_payload(primary.id),
        "skill_bindings": [skill.id for skill in listed],
        "_context_skill_catalog": [
            ContextSkillCatalogEntry(
                skill_id=skill.id, name=skill.name, rendered=render_metadata(skill)
            ).model_dump(mode="json")
            for skill in listed
        ],
    }


def _with_loaded(payload: dict, *skills: Skill) -> dict:
    from app.application.execution.loaded_skills import (
        LoadedSkill,
        request_field,
        with_loaded_skills,
    )
    from app.domain.execution.context_resources import skill_content_digest

    loaded = tuple(
        LoadedSkill(
            skill.id,
            skill_content_digest(skill),
            tuple(skill.allowed_tools) if skill.allowed_tools is not None else None,
        )
        for skill in skills
    )
    return with_loaded_skills(payload, request_field(loaded))


_A26_PRIMARY = Skill(id="sk-primary", name="Primary", slug="primary", allowed_tools=None)
_A26_SECOND = Skill(
    id="sk-second",
    name="Second",
    slug="second",
    body="Second instructions.",
    allowed_tools=["search_web", "shell_execute"],
)
_A26_THIRD = Skill(
    id="sk-third", name="Third", slug="third", body="Third.", allowed_tools=["search_web"]
)


@pytest.mark.asyncio
async def test_p3_a26_three_bindings_one_primary_load_narrows_only() -> None:
    skills = {skill.id: skill for skill in (_A26_PRIMARY, _A26_SECOND, _A26_THIRD)}
    catalog = _bound_catalog(skills)
    payload = _bindings_payload(_A26_PRIMARY, _A26_SECOND, _A26_THIRD)
    v3 = _pinned(3)

    snapshot = await catalog.definitions(payload, v3)
    assert "skill_load" in snapshot.tool_names
    assert {"search_web", "shell_execute", "read_file"} <= set(snapshot.tool_names)

    bound = await _bound(catalog, payload, v3, "skill_load", {"name": "Second"})
    result = await catalog.invoke(
        payload, v3, name="skill_load", arguments={"name": "Second"}, **bound
    )
    assert result["data"]["status"] == "loaded"
    assert "content" not in result["data"]
    assert result["_kernel_state"]["skill_loaded"]["skill_id"] == _A26_SECOND.id

    loaded = await catalog.definitions(_with_loaded(payload, _A26_SECOND, _A26_THIRD), v3)
    assert set(loaded.tool_names) <= set(snapshot.tool_names)
    assert set(loaded.tool_names) & {"search_web", "shell_execute"} == {"search_web"}
    # Kernel tools are never removed by a loaded skill (plan tools need a plan
    # store, tool_search a tiered catalog: neither is in this build).
    assert set(loaded.tool_names) == {"search_web", "skill_load", "context_read_source"}
    assert loaded.fingerprint != snapshot.fingerprint
    # Loading never widens: a tool outside the narrowed catalog is not callable.
    with pytest.raises(ToolInvocationError):
        await catalog.invoke(
            _with_loaded(payload, _A26_SECOND, _A26_THIRD),
            v3,
            name="read_file",
            arguments={"file": "/tmp/x"},
        )


@pytest.mark.asyncio
async def test_p3_restricted_primary_keeps_skill_load_and_loading_cannot_widen() -> None:
    primary = _A26_PRIMARY.model_copy(update={"allowed_tools": ["read_file"]})
    skills = {primary.id: primary, _A26_SECOND.id: _A26_SECOND}
    catalog = _bound_catalog(skills)
    payload = _bindings_payload(primary, _A26_SECOND)

    snapshot = await catalog.definitions(payload, _pinned(3))
    # Kernel tools (here skill_load and context paging) are exempt from the
    # primary skill's allow-list (final review I2).
    assert set(snapshot.tool_names) == {"read_file", "skill_load", "context_read_source"}
    loaded = await catalog.definitions(_with_loaded(payload, _A26_SECOND), _pinned(3))
    # search_web / shell_execute are in the loaded allow-list but never granted.
    assert set(loaded.tool_names) == {"skill_load", "context_read_source"}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, 2])
async def test_p3_skill_load_only_for_loading_pins(version) -> None:
    skills = {skill.id: skill for skill in (_A26_PRIMARY, _A26_SECOND)}
    catalog = _bound_catalog(skills)
    context = CONTEXT if version is None else _pinned(version)
    snapshot = await catalog.definitions(_bindings_payload(_A26_PRIMARY, _A26_SECOND), context)
    assert "skill_load" not in snapshot.tool_names


@pytest.mark.asyncio
async def test_p3_loaded_skill_not_listed_by_the_run_fails_closed() -> None:
    skills = {skill.id: skill for skill in (_A26_PRIMARY, _A26_SECOND, _A26_THIRD)}
    catalog = _bound_catalog(skills)
    payload = _bindings_payload(_A26_PRIMARY, _A26_SECOND)
    with pytest.raises(ValueError, match="SKILL_LOADED_STATE_INVALID"):
        await catalog.definitions(_with_loaded(payload, _A26_THIRD), _pinned(3))


@pytest.mark.asyncio
async def test_p3_loaded_skill_never_removes_plan_write() -> None:
    skills = {skill.id: skill for skill in (_A26_PRIMARY, _A26_THIRD)}
    catalog = _bound_catalog(skills)
    catalog._run_plans = SimpleNamespace()
    payload = _bindings_payload(_A26_PRIMARY, _A26_THIRD)
    loaded = await catalog.definitions(_with_loaded(payload, _A26_THIRD), _pinned(3))
    assert {"plan_write", "plan_update", "skill_load", "search_web"} <= set(loaded.tool_names)
    assert "shell_execute" not in loaded.tool_names


@pytest.mark.asyncio
async def test_p3_primary_skill_allowlist_never_removes_plan_write() -> None:
    """Final review I2: a plan_required Run whose primary skill lists no plan
    tools can still plan (kernel tools are exempt from the allow-list)."""
    primary = _A26_PRIMARY.model_copy(update={"allowed_tools": ["read_file"]})
    catalog = _bound_catalog({primary.id: primary})
    catalog._run_plans = SimpleNamespace()
    snapshot = await catalog.definitions(_payload(primary.id), _pinned(3))
    assert {"plan_write", "plan_update", "read_file"} <= set(snapshot.tool_names)
    assert "shell_execute" not in snapshot.tool_names
    assert "search_web" not in snapshot.tool_names


@pytest.mark.asyncio
async def test_p3_delegation_allowlist_never_removes_plan_write() -> None:
    """Final review I2: a delegated child whose tool_allowlist omits the plan
    tools keeps them (they never widen external capability)."""
    catalog = _bound_catalog({})
    catalog._run_plans = SimpleNamespace()
    payload = {
        **_payload(None),
        "_delegation": {"depth": 1, "tool_allowlist": ["read_file"]},
    }
    snapshot = await catalog.definitions(payload, _pinned(3))
    assert {"plan_write", "plan_update", "read_file"} <= set(snapshot.tool_names)
    assert "shell_execute" not in snapshot.tool_names


def test_p3_kernel_tools_are_exempt_only_from_their_own_pack() -> None:
    from app.application.execution.loaded_skills import NARROWING_EXEMPT_TOOLS, is_kernel_tool

    assert is_kernel_tool("plan_write", "plan")
    assert is_kernel_tool("context_read_source", "context")
    assert is_kernel_tool("tool_search", "tool_search")
    assert is_kernel_tool("skill_load", "skill_load")
    assert not is_kernel_tool("plan_write", "mcp")
    assert not is_kernel_tool("read_file", "platform")
    assert {"plan_write", "plan_update"} <= NARROWING_EXEMPT_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "edited", "deleted"])
async def test_p3_changed_unloaded_listed_skill_is_just_not_loadable(change) -> None:
    current = {
        "disabled": _A26_SECOND.model_copy(update={"enabled": False}),
        "edited": _A26_SECOND.model_copy(update={"description": "renamed"}),
        "deleted": None,
    }[change]
    skills = {_A26_PRIMARY.id: _A26_PRIMARY, _A26_THIRD.id: _A26_THIRD}
    if current is not None:
        skills[current.id] = current
    catalog = _bound_catalog(skills)
    payload = _bindings_payload(_A26_PRIMARY, _A26_SECOND, _A26_THIRD)
    v3 = _pinned(3)
    snapshot = await catalog.definitions(payload, v3)
    assert "skill_load" in snapshot.tool_names
    bound = await _bound(catalog, payload, v3, "skill_load", {"name": "Second"})
    with pytest.raises(ToolInvocationError, match="SKILL_NOT_LISTED"):
        await catalog.invoke(payload, v3, name="skill_load", arguments={"name": "Second"}, **bound)
    bound = await _bound(catalog, payload, v3, "skill_load", {"name": "Third"})
    result = await catalog.invoke(
        payload, v3, name="skill_load", arguments={"name": "Third"}, **bound
    )
    assert result["_kernel_state"]["skill_loaded"]["skill_id"] == _A26_THIRD.id


@pytest.mark.asyncio
async def test_p3_catalog_counts_primary_and_loaded_skills_against_the_budget() -> None:
    from app.domain.services.skills.skill_loader import MAX_SKILL_RENDERED_CHARS

    third = _A26_THIRD.model_copy(update={"allowed_tools": None})
    primary = _A26_PRIMARY.model_copy(
        update={"body": "p" * (MAX_SKILL_RENDERED_CHARS - len(render_active(third)) - 5)}
    )
    second = _A26_SECOND.model_copy(update={"allowed_tools": None})
    skills = {skill.id: skill for skill in (primary, second, third)}
    catalog = _bound_catalog(skills)
    payload = _with_loaded(_bindings_payload(primary, second, third), third)
    v3 = _pinned(3)
    bound = await _bound(catalog, payload, v3, "skill_load", {"name": "Second"})
    with pytest.raises(ToolInvocationError, match="SKILL_BUDGET_EXCEEDED"):
        await catalog.invoke(payload, v3, name="skill_load", arguments={"name": "Second"}, **bound)
