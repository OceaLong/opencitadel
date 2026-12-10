"""kill_process 终止整个进程组：timeout 下的脚本子进程不会残留（code_execute「确认停止」）。"""

import asyncio
import os
import shlex
import sys

import pytest
from app.services.shell import ShellService


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _child_pid(pidfile) -> int:
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        await asyncio.sleep(0.05)
    raise AssertionError("script never started")


async def _gone(pid: int) -> bool:
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


def _script(pidfile) -> str:
    code = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


@pytest.mark.parametrize("prefix", ["exec timeout -k 2 60", "timeout -k 2 60", ""])
async def test_kill_process_leaves_no_surviving_child(shell_service, tmp_path, prefix):
    pidfile = tmp_path / "child.pid"
    sid = ShellService.create_session_id()
    command = f"{prefix} {_script(pidfile)}".strip()
    result = await shell_service.exec_command(sid, str(tmp_path), command)
    assert result.status == "running"
    child = await _child_pid(pidfile)
    assert _alive(child)

    killed = await shell_service.kill_process(sid)

    assert killed.status == "terminated"
    assert await _gone(child), f"script child {child} survived kill_process"
