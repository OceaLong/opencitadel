"""exec-command 的「确定未执行」错误码（code_execute 据此判定 not_applied，P3-09）。"""

import pytest
from app.interfaces.errors.exception_handler import register_exception_handlers
from app.services import shell as shell_module
from app.services.shell import (
    SHELL_COMMAND_NOT_STARTED,
    ShellCommandNotStartedException,
    ShellService,
)
from fastapi import FastAPI


async def test_missing_exec_dir_is_refused_before_spawn(shell_service, tmp_path):
    sid = ShellService.create_session_id()
    with pytest.raises(ShellCommandNotStartedException) as raised:
        await shell_service.exec_command(sid, str(tmp_path / "missing"), "echo hi")
    assert raised.value.data == {"error_code": SHELL_COMMAND_NOT_STARTED}
    assert raised.value.status_code == 400
    assert sid not in shell_service.active_shells


async def test_spawn_failure_is_not_started(shell_service, monkeypatch):
    async def broken(cls, exec_dir, command):
        raise OSError("fork failed")

    monkeypatch.setattr(ShellService, "_create_process", classmethod(broken))
    sid = ShellService.create_session_id()
    with pytest.raises(ShellCommandNotStartedException) as raised:
        await shell_service.exec_command(sid, None, "echo hi")
    assert raised.value.data == {"error_code": SHELL_COMMAND_NOT_STARTED}
    assert sid not in shell_service.active_shells


async def test_failure_after_spawn_carries_no_not_started_code(shell_service, monkeypatch):
    sid = ShellService.create_session_id()

    async def broken_wait(session_id, seconds=None):
        raise RuntimeError("reader broke")

    monkeypatch.setattr(shell_service, "wait_process", broken_wait)
    # Post-spawn failures keep their "running" semantics; never "not started".
    result = await shell_service.exec_command(sid, None, "sleep 5")
    assert result.status == "running"
    assert sid in shell_service.active_shells
    assert shell_module.SHELL_COMMAND_NOT_STARTED == "SHELL_COMMAND_NOT_STARTED"


async def test_handler_exposes_only_the_error_code():
    import json

    from app.interfaces.errors.exceptions import AppException

    app = FastAPI()
    register_exception_handlers(app)
    handle = app.exception_handlers[AppException]

    response = await handle(None, ShellCommandNotStartedException("当前目录不存在: /x"))
    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["data"] == {"error_code": SHELL_COMMAND_NOT_STARTED}
    generic = AppException(msg="命令执行失败", data={"session_id": "s", "command": "secret"})
    assert json.loads((await handle(None, generic)).body)["data"] == {}
