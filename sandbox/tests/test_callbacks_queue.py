"""code.execute 回调队列：真实 uvicorn + 真实文件 spool + 线程里运行的 opencitadel_tools 客户端。"""

import asyncio
import json
import os
import sys
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import callbacks as callbacks_module
from app.services.callbacks import CallbackService

from app.interfaces.endpoints import callbacks as callbacks_endpoint

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools_client"))
import opencitadel_tools

EXECUTION_ID = "exec-0001"
CALLBACK_TOKEN = "k" * 48


@pytest.fixture
async def callback_api(proxy_server, tmp_path, monkeypatch):
    from app.main import app

    root = tmp_path / "callbacks"
    service = CallbackService(root=root)
    app.dependency_overrides[callbacks_endpoint.get_callback_service] = lambda: service
    monkeypatch.setenv("OPENCITADEL_CALLBACK_ROOT", str(root))
    monkeypatch.setenv("OPENCITADEL_EXECUTION_ID", EXECUTION_ID)
    monkeypatch.setenv("OPENCITADEL_CALLBACK_TIMEOUT_S", "10")
    api = SimpleNamespace(host=proxy_server.host, token=proxy_server.token, root=root)
    yield api
    app.dependency_overrides.pop(callbacks_endpoint.get_callback_service, None)


def _request(
    api, method, path, body=None, *, bearer=True, execution=EXECUTION_ID, token=CALLBACK_TOKEN
):
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {api.token}"
    if execution is not None:
        headers["X-OpenCitadel-Execution-Id"] = execution
    if token is not None:
        headers["X-OpenCitadel-Callback-Token"] = token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://{api.host}{path}", data=data, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


async def _call(api, *args, **kwargs):
    return await asyncio.to_thread(_request, api, *args, **kwargs)


async def _open(api, allowed=("kb_search",), **extra):
    status, body = await _call(
        api,
        "POST",
        "/api/callbacks/sessions",
        {
            "execution_id": EXECUTION_ID,
            "callback_token": CALLBACK_TOKEN,
            "allowed_callbacks": list(allowed),
            **extra,
        },
    )
    assert status == 200, body
    return body["data"]


class _ClientThread:
    """在线程里运行 opencitadel_tools.call，模拟脚本进程阻塞等待结果。"""

    def __init__(self, name, **arguments):
        self.result = None
        self.error = None
        self._thread = threading.Thread(target=self._run, args=(name, arguments), daemon=True)
        self._thread.start()

    def _run(self, name, arguments):
        try:
            self.result = opencitadel_tools.call(name, **arguments)
        except BaseException as exc:  # noqa: BLE001 - 测试里把任何异常带回主线程断言
            self.error = exc

    async def join(self, limit_s=15):
        await asyncio.to_thread(self._thread.join, limit_s)
        assert not self._thread.is_alive(), "client still blocked"


async def test_pending_long_poll_returns_new_request_then_result_unblocks_client(callback_api):
    await _open(callback_api)
    client = _ClientThread("kb_search", query="x")

    status, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert status == 200, body
    assert body["data"] == [
        {
            "id": "000000",
            "ordinal": 0,
            "name": "kb_search",
            "arguments": {"query": "x"},
            "created_at": body["data"][0]["created_at"],
        }
    ]
    # 已交付的请求不会在普通长轮询里重复出现。
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=0")
    assert status == 200
    assert body["data"] == []
    # 崩溃恢复：redeliver 返回尚未回填的请求。
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending?redeliver=true")
    assert [item["id"] for item in body["data"]] == ["000000"]

    status, body = await _call(
        callback_api, "POST", "/api/callbacks/000000/result", {"result": {"hits": [1, 2]}}
    )
    assert status == 200, body
    await client.join()
    assert client.error is None
    assert client.result == {"hits": [1, 2]}

    # 回填后不再 redeliver；DELETE 清空 spool 并关闭会话。
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?redeliver=true")
    assert body["data"] == []
    status, _ = await _call(callback_api, "DELETE", "/api/callbacks")
    assert status == 200
    assert not (callback_api.root / EXECUTION_ID).exists()
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 403


async def test_sequential_calls_get_deterministic_ordinals(callback_api):
    await _open(callback_api)
    for expected in ("000000", "000001", "000002"):
        client = _ClientThread("kb_search", query=expected)
        _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
        assert [item["id"] for item in body["data"]] == [expected]
        assert body["data"][0]["arguments"] == {"query": expected}
        await _call(callback_api, "POST", f"/api/callbacks/{expected}/result", {"result": {}})
        await client.join()
        assert client.result == {}


async def test_pending_requires_token(callback_api):
    await _open(callback_api)
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending", bearer=False)
    assert status == 401
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending", token=None)
    assert status == 403
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending", token="x" * 48)
    assert status == 403
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending", execution="other")
    assert status == 403
    status, _ = await _call(
        callback_api, "POST", "/api/callbacks/000000/result", {"result": {}}, token="x" * 48
    )
    assert status == 403
    status, _ = await _call(callback_api, "DELETE", "/api/callbacks", token="x" * 48)
    assert status == 403
    assert (callback_api.root / EXECUTION_ID).is_dir()
    # 未带 Bearer 不能开会话。
    status, _ = await _call(
        callback_api,
        "POST",
        "/api/callbacks/sessions",
        {"execution_id": "e2", "callback_token": CALLBACK_TOKEN},
        bearer=False,
    )
    assert status == 401


async def test_reopen_session_requires_same_token(callback_api):
    await _open(callback_api)
    await _open(callback_api)  # 同 token 重开幂等（内核崩溃恢复）
    status, _ = await _call(
        callback_api,
        "POST",
        "/api/callbacks/sessions",
        {
            "execution_id": EXECUTION_ID,
            "callback_token": "z" * 48,
            "allowed_callbacks": ["kb_search"],
        },
    )
    assert status == 409


async def test_expired_session_is_refused(callback_api, monkeypatch):
    await _open(callback_api, ttl_s=1)
    now = callbacks_module.time.time()
    monkeypatch.setattr(callbacks_module.time, "time", lambda: now + 5)
    status, _ = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 403


async def test_result_post_is_idempotent(callback_api):
    await _open(callback_api)
    client = _ClientThread("kb_search", query="x")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert body["data"][0]["id"] == "000000"

    first = await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {"a": 1}})
    second = await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {"a": 1}})
    assert first[0] == 200
    assert second[0] == 200
    conflict, _ = await _call(
        callback_api, "POST", "/api/callbacks/000000/result", {"result": {"a": 2}}
    )
    assert conflict == 409
    await client.join()
    assert client.result == {"a": 1}

    # 未交付/不存在的 id、格式错误的 id、result 与 error 同时缺省均拒绝。
    assert (await _call(callback_api, "POST", "/api/callbacks/000001/result", {"result": {}}))[
        0
    ] == 404
    assert (await _call(callback_api, "POST", "/api/callbacks/..%2Fx/result", {"result": {}}))[
        0
    ] == 404
    assert (await _call(callback_api, "POST", "/api/callbacks/000000/result", {}))[0] == 422


async def test_error_result_raises_callback_error_in_client(callback_api):
    await _open(callback_api)
    client = _ClientThread("kb_search", query="x")
    await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    status, _ = await _call(
        callback_api,
        "POST",
        "/api/callbacks/000000/result",
        {"error": {"code": "TOOL_FAILED", "message": "boom"}},
    )
    assert status == 200
    await client.join()
    assert isinstance(client.error, opencitadel_tools.CallbackError)
    assert client.error.code == "TOOL_FAILED"


async def test_callback_not_on_allowlist_is_refused_without_reaching_kernel(callback_api):
    await _open(callback_api, allowed=("kb_search",))
    client = _ClientThread("shell_exec", command="rm -rf /")
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=1")
    assert status == 200
    assert body["data"] == []
    await client.join()
    assert isinstance(client.error, opencitadel_tools.CallbackError)
    assert client.error.code == "TOOL_NOT_CALLABLE_FROM_CODE"
    # 被拒的请求不占用序号。
    client = _ClientThread("kb_search", query="y")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert [item["id"] for item in body["data"]] == ["000000"]
    await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {}})
    await client.join()


async def test_max_calls_limit_and_forged_spool_files(callback_api):
    await _open(callback_api, max_calls=1)
    spool = callback_api.root / EXECUTION_ID
    client = _ClientThread("kb_search", query="first")
    await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {}})
    await client.join()

    client = _ClientThread("kb_search", query="second")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=1")
    assert body["data"] == []
    await client.join()
    assert client.error.code == "CALLBACK_LIMIT_EXCEEDED"

    # 脚本绕过客户端直接写入伪造/超大请求：服务端就地回错误，不进入队列。
    nonce = uuid.uuid4().hex
    (spool / f"{nonce}.req.json").write_bytes(b"{" + b" " * (70 * 1024) + b"}")
    bad = uuid.uuid4().hex
    (spool / f"{bad}.req.json").write_text(
        json.dumps({"id": "other", "name": "kb_search", "arguments": {}})
    )
    (spool / "../escape.req.json").write_text("{}")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=0")
    assert body["data"] == []
    assert (
        json.loads((spool / f"{nonce}.res.json").read_text())["error"]["code"]
        == "CALLBACK_ARGUMENTS_TOO_LARGE"
    )
    assert (
        json.loads((spool / f"{bad}.res.json").read_text())["error"]["code"]
        == "CALLBACK_REQUEST_INVALID"
    )


async def test_in_flight_backpressure(callback_api):
    await _open(callback_api, max_in_flight=1)
    first = _ClientThread("kb_search", query="1")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert [item["id"] for item in body["data"]] == ["000000"]
    second = _ClientThread("kb_search", query="2")
    await asyncio.sleep(0.2)
    # 队列已满（1 个未回填）：第二个请求暂不编号，留在 spool 里等待。
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=0.3")
    assert body["data"] == []
    await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {"n": 1}})
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert [item["id"] for item in body["data"]] == ["000001"]
    await _call(callback_api, "POST", "/api/callbacks/000001/result", {"result": {"n": 2}})
    await first.join()
    await second.join()
    assert (first.result, second.result) == ({"n": 1}, {"n": 2})


async def test_results_only_reach_matching_execution(callback_api, monkeypatch):
    other_token = "o" * 48
    await _open(callback_api)
    status, _ = await _call(
        callback_api,
        "POST",
        "/api/callbacks/sessions",
        {
            "execution_id": "exec-0002",
            "callback_token": other_token,
            "allowed_callbacks": ["kb_search"],
        },
    )
    assert status == 200
    client = _ClientThread("kb_search", query="x")
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?wait_s=10")
    assert body["data"][0]["id"] == "000000"
    # 另一个执行的 token 不能取走或回填本执行的回调。
    _, body = await _call(
        callback_api,
        "GET",
        "/api/callbacks/pending?redeliver=true",
        execution="exec-0002",
        token=other_token,
    )
    assert body["data"] == []
    status, _ = await _call(
        callback_api,
        "POST",
        "/api/callbacks/000000/result",
        {"result": {"leak": True}},
        execution="exec-0002",
        token=other_token,
    )
    assert status == 404
    await _call(callback_api, "POST", "/api/callbacks/000000/result", {"result": {"ok": 1}})
    await client.join()
    assert client.result == {"ok": 1}


def test_client_errors_are_clear(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCITADEL_EXECUTION_ID", raising=False)
    with pytest.raises(RuntimeError, match=r"only works inside a code\.execute script"):
        opencitadel_tools.call("kb_search", query="x")

    monkeypatch.setenv("OPENCITADEL_CALLBACK_ROOT", str(tmp_path))
    monkeypatch.setenv("OPENCITADEL_EXECUTION_ID", "e1")
    with pytest.raises(RuntimeError, match="does not exist"):
        opencitadel_tools.call("kb_search", query="x")

    (tmp_path / "e1").mkdir()
    with pytest.raises(ValueError, match="invalid tool name"):
        opencitadel_tools.call("../evil")
    with pytest.raises(TypeError, match="JSON-serialisable"):
        opencitadel_tools.call("kb_search", query=object())
    with pytest.raises(ValueError, match="exceed"):
        opencitadel_tools.call("kb_search", query="x" * (65 * 1024))

    monkeypatch.setenv("OPENCITADEL_CALLBACK_TIMEOUT_S", "0.2")
    with pytest.raises(TimeoutError):
        opencitadel_tools.call("kb_search", query="x")
    assert os.listdir(tmp_path / "e1") == []


def test_client_library_is_stdlib_only():
    source = (Path(opencitadel_tools.__file__)).read_text()
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from ")) and not line.startswith("from __future__")
    }
    assert imports <= {"contextlib", "json", "os", "re", "time", "uuid", "datetime", "typing"}


def test_image_installs_client_library_into_venv_site_packages():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert (
        "tools_client/opencitadel_tools.py /venv/lib/python3.12/site-packages/opencitadel_tools.py"
        in dockerfile
    )
    assert callbacks_module.CALLBACK_ROOT == opencitadel_tools.CALLBACK_ROOT
    assert (
        f"install -d -m 0700 /home/ubuntu/.opencitadel {opencitadel_tools.CALLBACK_ROOT}"
        in dockerfile
    )


# ---- Fix round 1: 对抗性 spool 条目（评审者用例移植）---------------------------------


def _raw_request(spool, arguments_json):
    nonce = uuid.uuid4().hex
    body = '{"id":"%s","name":"kb_search","arguments":%s}' % (nonce, arguments_json)  # noqa: UP031
    (spool / f"{nonce}.req.json").write_bytes(body.encode())
    return nonce


def _error_code(spool, nonce):
    return json.loads((spool / f"{nonce}.res.json").read_text())["error"]["code"]


@pytest.mark.parametrize("arguments_json", ['{"x": NaN}', '{"x": 1e400}', '{"x": "\\ud800"}'])
async def test_poison_values_are_contained_and_do_not_block_queue(callback_api, arguments_json):
    await _open(callback_api)
    spool = callback_api.root / EXECUTION_ID
    poison = _raw_request(spool, arguments_json)
    os.utime(spool / f"{poison}.req.json", ns=(1, 1))  # 保证毒条目排在前面
    good = _raw_request(spool, '{"q": "ok"}')

    status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 200, body
    assert [(item["id"], item["arguments"]) for item in body["data"]] == [("000000", {"q": "ok"})]
    assert _error_code(spool, poison) == "CALLBACK_REQUEST_INVALID"
    assert not (spool / f"{good}.res.json").exists()
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 200
    assert body["data"] == []
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending?redeliver=true")
    assert status == 200
    assert [item["id"] for item in body["data"]] == ["000000"]


@pytest.mark.parametrize("depth", [40, 900, 20000])
async def test_deeply_nested_arguments_are_refused(callback_api, depth):
    await _open(callback_api)
    spool = callback_api.root / EXECUTION_ID
    nonce = _raw_request(spool, '{"x":' + "[" * depth + "]" * depth + "}")
    for _ in range(2):
        status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
        assert status == 200, body
        assert body["data"] == []
    assert _error_code(spool, nonce) == "CALLBACK_REQUEST_INVALID"


async def test_session_slot_exhaustion_returns_typed_error(callback_api):
    for index in range(callbacks_module.MAX_SESSIONS):
        status, _ = await _call(
            callback_api,
            "POST",
            "/api/callbacks/sessions",
            {"execution_id": f"junk{index}", "callback_token": "j" * 32},
        )
        assert status == 200
    status, body = await _call(
        callback_api,
        "POST",
        "/api/callbacks/sessions",
        {"execution_id": "real-next", "callback_token": "r" * 32},
    )
    assert status == 503
    assert body["data"]["error_code"] == "CALLBACK_SESSION_SLOTS_EXHAUSTED"
    status, body = await _call(
        callback_api,
        "POST",
        "/api/callbacks/sessions",
        {"execution_id": "junk0", "callback_token": "x" * 32},
    )
    assert status == 409
    assert body["data"]["error_code"] == "CALLBACK_SESSION_CONFLICT"
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending", execution="junk0")
    assert status == 403
    assert body["data"]["error_code"] == "CALLBACK_SESSION_NOT_AUTHORIZED"


async def test_symlink_to_fifo_request_is_refused_without_blocking(callback_api, tmp_path):
    await _open(callback_api)
    spool = callback_api.root / EXECUTION_ID
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    nonce = uuid.uuid4().hex
    os.symlink(fifo, spool / f"{nonce}.req.json")
    status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 200, body
    assert _error_code(spool, nonce) == "CALLBACK_REQUEST_INVALID"
    assert not (spool / f"{nonce}.req.json").exists(follow_symlinks=False)
    assert fifo.exists()


async def test_spool_dir_replaced_by_symlink_is_never_followed(callback_api, tmp_path):
    await _open(callback_api)
    spool = callback_api.root / EXECUTION_ID
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.rename(spool, tmp_path / "old")
    os.symlink(target, spool)
    nonce = _raw_request(target, '{"x": 1}')

    status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
    assert status == 200
    assert body["data"] == []
    assert sorted(os.listdir(target)) == [f"{nonce}.req.json"]
    status, _ = await _call(callback_api, "DELETE", "/api/callbacks")
    assert status == 200
    assert not spool.exists(follow_symlinks=False)
    assert (target / f"{nonce}.req.json").exists()

    # 重开会话时被替换的路径换回真实目录。
    os.symlink(target, spool)
    await _open(callback_api)
    assert spool.is_dir()
    assert not spool.is_symlink()
    assert target.exists()


async def test_directory_entries_are_quarantined_not_retried(callback_api):
    await _open(callback_api)
    spool = callback_api.root / EXECUTION_ID
    dir_request = uuid.uuid4().hex
    (spool / f"{dir_request}.req.json").mkdir()
    dir_result = uuid.uuid4().hex
    (spool / f"{dir_result}.res.json").mkdir()
    (spool / f"{dir_result}.req.json").write_text("garbage")
    good = _raw_request(spool, '{"q": "ok"}')

    for _ in range(2):
        status, body = await _call(callback_api, "GET", "/api/callbacks/pending")
        assert status == 200, body
    assert _error_code(spool, dir_request) == "CALLBACK_REQUEST_INVALID"
    assert not (spool / f"{dir_request}.req.json").exists()
    assert not (spool / f"{dir_result}.req.json").exists()
    assert (spool / f"{dir_result}.res.json").is_dir()
    _, body = await _call(callback_api, "GET", "/api/callbacks/pending?redeliver=true")
    assert [item["arguments"] for item in body["data"]] == [{"q": "ok"}]
    assert not (spool / f"{good}.res.json").exists()
