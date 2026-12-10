from types import SimpleNamespace

import pytest
from app.services import file as file_module
from app.services import shell as shell_module
from app.services import supervisor as supervisor_module
from app.services.shell import ShellService
from app.services.supervisor import SupervisorService


@pytest.fixture
def sandbox_home(tmp_path, monkeypatch):
    """将FileService的home目录与允许根白名单收紧到一个隔离的临时目录。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(file_module, "SANDBOX_HOME_DIR", str(home))
    monkeypatch.setattr(file_module, "SANDBOX_ALLOWED_ROOTS", (str(home),))
    return home


@pytest.fixture
async def shell_service():
    svc = ShellService()
    yield svc
    for sid in list(svc.active_shells):
        await svc._remove_session(sid)


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr(shell_module, "MAX_ACTIVE_SHELLS", 2)
    monkeypatch.setattr(shell_module, "SHELL_SESSION_TTL_SECONDS", 1)


@pytest.fixture
def supervisor_service(monkeypatch):
    """构造一个不会连接真实supervisor.sock、也不会驻留后台定时器的SupervisorService。"""
    # server_timeout_minutes 默认非None会触发_setup_timer创建后台任务/线程，
    # 测试环境中没有必要保留，直接禁用以避免遗留悬挂的asyncio task/线程。
    from app.core import config as config_module

    class _NoneTimeoutSettings:
        log_level = "INFO"
        server_timeout_minutes = None

    monkeypatch.setattr(config_module, "get_settings", lambda: _NoneTimeoutSettings())
    monkeypatch.setattr(supervisor_module, "get_settings", lambda: _NoneTimeoutSettings())

    svc = SupervisorService()
    yield svc
    if svc.shutdown_task:
        svc.shutdown_task.cancel()
    if svc.shutdown_timer:
        svc.shutdown_timer.cancel()
    # monkeypatch会在本fixture之后自动把get_settings还原为原始的lru_cache函数，
    # 无需(也不能，因为此时它是已被替换的lambda)再手动cache_clear。


@pytest.fixture
def fake_supervisor_rpc(monkeypatch):
    """Stub SupervisorService._call_rpc，让测试无需真实的supervisor.sock即可跑通调用链。

    返回一个带有 .calls（调用记录）和 .responses（method_name -> 返回值,可在用例中改写）
    的命名空间；未在responses中登记的方法名默认返回字符串"ok"。
    """
    calls = []
    responses = {"supervisor.getAllProcessInfo": []}

    async def _fake_call_rpc(self, method_name, *args):
        calls.append((method_name, args))
        return responses.get(method_name, "ok")

    monkeypatch.setattr(SupervisorService, "_call_rpc", _fake_call_rpc)
    return SimpleNamespace(calls=calls, responses=responses)


@pytest.fixture
async def proxy_server(monkeypatch):
    """在随机端口上启动真实的 uvicorn 承载 app.main:app，让 VNC/CDP 反代测试走完整的
    HTTP/WebSocket 握手（Starlette 的 http 中间件不作用于 WS 路由，必须用真实握手覆盖）。

    返回 host（"127.0.0.1:<port>"）与期望的 Bearer token。
    """
    import asyncio

    import uvicorn
    from app.core import middleware as middleware_module

    from app.main import app

    token = "test-sandbox-token"
    monkeypatch.setenv("SANDBOX_ACCESS_TOKEN", token)
    # 自动续期中间件会惰性构造 SupervisorService 并挂后台定时器，测试中用哑对象替代。
    monkeypatch.setattr(
        middleware_module,
        "get_supervisor_service",
        lambda: SimpleNamespace(timeout_active=False, expand_enabled=False),
    )

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())
    # uvicorn 只暴露 bool 标志，没有可等待的 Event，只能轮询
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]

    yield SimpleNamespace(host=f"127.0.0.1:{port}", token=token)

    server.should_exit = True
    await serve_task
