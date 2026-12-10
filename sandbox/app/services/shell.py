import asyncio
import codecs
import contextlib
import getpass
import logging
import os.path
import re
import signal
import socket
import time
import uuid

from anyio import Path as AsyncPath

from app.interfaces.errors.exceptions import (
    AppException,
    BadRequestException,
    NotFoundException,
)
from app.models.shell import (
    ConsoleRecord,
    Shell,
    ShellExecuteResult,
    ShellKillResult,
    ShellReadResult,
    ShellWaitResult,
    ShellWriteResult,
)

# exec-command refused before any process was spawned (provably not run):
# returned as ``data.error_code`` so a caller may retry safely. Any other
# exec-command failure may come after the spawn.
SHELL_COMMAND_NOT_STARTED = "SHELL_COMMAND_NOT_STARTED"


def _session_members(session_id: int) -> list[int]:
    """Linux：同一会话（sid == 命令进程 pid）内的全部进程。

    命令内部可能另建进程组（GNU timeout 非 --foreground 时会 setpgid），
    只按进程组发信号会漏掉它们；按会话扫描 /proc 补齐。无 /proc 时返回空。
    """
    members: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return members
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as stat:
                fields = stat.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        # fields: state, ppid, pgrp, session, ...
        if len(fields) > 3 and fields[3] == str(session_id):
            members.append(int(entry))
    return members


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    """向命令的整个会话发信号（进程以 start_new_session 启动，sid == pgid == pid）。"""
    # 进程组已不存在时忽略
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, sig)
    for pid in _session_members(process.pid):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue


class ShellCommandNotStartedException(BadRequestException):
    """exec-command 在创建子进程之前被拒绝（命令确定未执行）。"""

    def __init__(self, msg: str) -> None:
        super().__init__(msg)
        self.data = {"error_code": SHELL_COMMAND_NOT_STARTED}


logger = logging.getLogger(__name__)

MAX_ACTIVE_SHELLS = 50
MAX_SHELL_OUTPUT_BYTES = 5 * 1024 * 1024
SHELL_SESSION_TTL_SECONDS = 3600
_EXEC_WAIT_SECONDS = 5
_READER_CANCEL_TIMEOUT_SECONDS = 1


class ShellService:
    """Shell命令服务"""

    active_shells: dict[str, Shell]

    def __init__(self) -> None:
        self.active_shells = {}
        self._session_last_active: dict[str, float] = {}
        self._reader_tasks: set[asyncio.Task[None]] = set()
        self._output_readers: dict[asyncio.subprocess.Process, asyncio.Task[None]] = {}

    def _start_reader_task(
        self,
        session_id: str,
        process: asyncio.subprocess.Process,
    ) -> None:
        task = asyncio.create_task(self._start_output_reader(session_id, process))
        self._reader_tasks.add(task)
        self._output_readers[process] = task
        task.add_done_callback(self._reader_task_done)

    def _reader_task_done(self, task: asyncio.Task[None]) -> None:
        self._reader_tasks.discard(task)
        # Keep the current command's completed reader, including its failure,
        # until session replacement/removal. At most one is retained per shell.
        if task.cancelled():
            return
        if error := task.exception():
            logger.error("Shell output reader failed: %r", error)

    async def _cancel_reader(self, process: asyncio.subprocess.Process) -> None:
        task = self._output_readers.pop(process, None)
        if task is not None and not task.done():
            task.cancel()
            # A pipe held by a descendant must not make session replacement or
            # removal wait forever. The process guard also blocks late writes.
            await asyncio.wait({task}, timeout=_READER_CANCEL_TIMEOUT_SECONDS)

    @classmethod
    def _get_display_path(cls, path: str) -> str:
        """获取显示路径，将~替换成用户主目录"""
        # 1.使用程序获取跨平台下用户的主目录
        home_dir = os.path.expanduser("~")
        logger.debug("主目录: %s, 路径: %s", home_dir, path)

        # 2.判断传递进来的路径是否是主路径，如果是则替换成~
        if path.startswith(home_dir):
            return path.replace(home_dir, "~", 1)
        return path

    def _format_ps1(self, exec_dir: str) -> str:
        """格式化命令结构提示，增强交互体验，例如: root@myserver:/var/log $"""
        username = getpass.getuser()
        hostname = socket.gethostname()
        display_dir = self._get_display_path(exec_dir)
        return f"{username}@{hostname}:{display_dir} $"

    @classmethod
    async def _create_process(cls, exec_dir: str, command: str) -> asyncio.subprocess.Process:
        """根据传递的执行目录+命令创建一个asyncio管理的子进程"""
        # 1.ubuntu系统统一使用/bin/bash这个解释器
        logger.debug("在目录 %s 下使用命令 %s 创建一个子进程", exec_dir, command)
        shell_exec = "/bin/bash"

        # 3.创建一个系统级的子进程用来执行shell命令
        return await asyncio.create_subprocess_shell(
            command,  # 要执行的命令
            executable=shell_exec,  # 执行解释器
            cwd=exec_dir,
            stdout=asyncio.subprocess.PIPE,  # 创建管道以捕获标准输出
            stderr=asyncio.subprocess.STDOUT,  # 将标准错误重定向到标准输出流
            stdin=asyncio.subprocess.PIPE,  # 创建管道以允许标准输入
            limit=1024 * 1024,  # 设置缓冲区大小并限制为1MB
            # 独立会话/进程组（pgid == pid）：kill_process 按进程组终止，
            # 命令派生的子进程（如 timeout 下的 python）一并结束，不会残留。
            start_new_session=True,
        )

    async def _spawn(self, exec_dir: str, command: str) -> asyncio.subprocess.Process:
        """创建子进程；创建失败时命令确定未执行（SHELL_COMMAND_NOT_STARTED）。"""
        try:
            return await self._create_process(exec_dir, command)
        except (OSError, ValueError) as e:
            raise ShellCommandNotStartedException(f"命令未能启动: {e!s}") from e

    async def _start_output_reader(
        self, session_id: str, process: asyncio.subprocess.Process
    ) -> None:
        """启动协程以连续读取进程输出并将其存储到会话中"""
        # 1.ubuntu系统统一使用utf-8编码
        logger.debug("正在启用会话输出读取器: %s", session_id)
        encoding = "utf-8"

        # 2.创建增量编码器（解决字符被切断的问题）
        decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        shell = self.active_shells.get(session_id)
        if shell is None or shell.process is not process:
            return
        console_record = shell.console_records[-1] if shell.console_records else None

        while True:
            # 3.判断子进程是否有标准输出管道
            if process.stdout:
                try:
                    # 4.读取缓存区的数据，假设一次读取4096
                    buffer = await process.stdout.read(4096)
                    if not buffer:
                        break

                    # 5.使用编码器进行编码，同时设置final=False标识未结束
                    output = decoder.decode(buffer, final=False)

                    # 6.判断会话是否存在
                    if (
                        self.active_shells.get(session_id) is not shell
                        or shell.process is not process
                    ):
                        return
                    # 7.更新本次命令的会话输出和控制台记录
                    shell.output += output
                    if console_record is not None:
                        console_record.output += output
                    self._truncate_shell_output(shell)
                except (OSError, RuntimeError, ValueError) as e:
                    logger.error("读取进程输出时错误: %s", e)
                    raise AppException("Shell output collection failed") from e
            else:
                break

        logger.debug("会话 %s 的输出读取器已完成", session_id)

    @classmethod
    def _remove_ansi_escape_codes(cls, text: str) -> str:
        """从文本中删除ANSI转义字符"""
        ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
        return ansi_escape.sub("", text)

    def _touch_session(self, session_id: str) -> None:
        self._session_last_active[session_id] = time.monotonic()

    def _truncate_shell_output(self, shell: Shell) -> None:
        if len(shell.output.encode("utf-8", errors="replace")) <= MAX_SHELL_OUTPUT_BYTES:
            return
        shell.output = shell.output[-MAX_SHELL_OUTPUT_BYTES:]
        if shell.console_records:
            last_record = shell.console_records[-1]
            if len(last_record.output.encode("utf-8", errors="replace")) > MAX_SHELL_OUTPUT_BYTES:
                last_record.output = last_record.output[-MAX_SHELL_OUTPUT_BYTES:]

    async def _cleanup_expired_sessions(self) -> None:
        now = time.monotonic()
        expired_ids = [
            session_id
            for session_id, last_active in self._session_last_active.items()
            if now - last_active > SHELL_SESSION_TTL_SECONDS
        ]
        for session_id in expired_ids:
            await self._remove_session(session_id)

    async def _remove_session(self, session_id: str) -> None:
        shell = self.active_shells.pop(session_id, None)
        self._session_last_active.pop(session_id, None)
        if shell is None:
            return
        process = shell.process
        try:
            if process.returncode is None:
                try:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), timeout=1)
                except (OSError, RuntimeError, ValueError):
                    process.kill()
        finally:
            await self._cancel_reader(process)

    async def _ensure_session_capacity(self) -> None:
        await self._cleanup_expired_sessions()
        if len(self.active_shells) < MAX_ACTIVE_SHELLS:
            return
        oldest_id = min(
            self._session_last_active,
            key=self._session_last_active.get,
            default=None,
        )
        if oldest_id:
            await self._remove_session(oldest_id)

    @classmethod
    def create_session_id(cls) -> str:
        """创建会话id，使用uuid4生成唯一值"""
        session_id = str(uuid.uuid4())
        logger.info("创建一个新的Shell会话ID: %s", session_id)
        return session_id

    def get_console_records(self, session_id: str) -> list[ConsoleRecord]:
        """从指定会话中获取控制台记录"""
        # 1.判断下传递的会话是否存在
        logger.debug("正在获取Shell会话的控制台记录: %s", session_id)
        if session_id not in self.active_shells:
            logger.error("Shell会话不存在: %s", session_id)
            raise NotFoundException(f"Shell会话不存在: {session_id}")

        # 2.获取原始的控制台记录列表
        console_records = self.active_shells[session_id].console_records
        return [
            ConsoleRecord(
                ps1=console_record.ps1,
                command=console_record.command,
                output=self._remove_ansi_escape_codes(console_record.output),
            )
            for console_record in console_records
        ]

    async def wait_process(self, session_id: str, seconds: int | None = None) -> ShellWaitResult:
        """传递会话id+时间，等待子进程结束"""
        # 1.判断下传递的会话是否存在
        logger.debug("正在Shell会话中等待进程: %s, 超时: %ss", session_id, seconds)
        if session_id not in self.active_shells:
            logger.error("Shell会话不存在: %s", session_id)
            raise NotFoundException(f"Shell会话不存在: {session_id}")

        # 2.获取会话和子进程
        shell = self.active_shells[session_id]
        process = shell.process
        reader = self._output_readers.get(process)

        try:
            # 3.判断是否设置seconds
            seconds = 60 if seconds is None or seconds <= 0 else seconds
            async with asyncio.timeout(seconds):
                await process.wait()
                if reader is not None:
                    # Waiting for the process alone does not mean its stdout
                    # reader has published every byte. Keep one total budget,
                    # and leave collection alive after timeout/caller cancel.
                    await asyncio.shield(reader)

            if self.active_shells.get(session_id) is not shell or shell.process is not process:
                raise AppException("Shell command was replaced while waiting")

            # 4.记录日志并返回等待结果
            logger.info("进程已完成, 返回代码为: %s", process.returncode)
            return ShellWaitResult(returncode=process.returncode)
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            # Retiring this command cancels its reader, not the HTTP caller.
            raise AppException("Shell command output reader was replaced") from exc
        except TimeoutError as exc:
            # 记录日志并抛出BadRequest异常
            logger.warning("Shell会话进程等待超时: %ss", seconds)
            raise BadRequestException(f"Shell会话进程等待超时: {seconds}s") from exc
        except (OSError, RuntimeError, ValueError) as e:
            # 记录日志并抛出AppException
            logger.error("Shell会话进程等待过程出错: %s", e)
            raise AppException(f"Shell会话进程等待过程出错: {e!s}") from e

    async def read_shell_output(self, session_id: str, console: bool = False) -> ShellReadResult:
        """根据传递的会话id+是否输出控制台记录获取Shell命令结果"""
        # 1.判断下传递的会话是否存在
        logger.debug("查看Shell会话内容: %s", session_id)
        if session_id not in self.active_shells:
            logger.error("Shell会话不存在: %s", session_id)
            raise NotFoundException(f"Shell会话不存在: {session_id}")

        # 2.获取会话
        shell = self.active_shells[session_id]

        # 3.获取原生输出并移除额外字符
        raw_output = shell.output
        clean_output = self._remove_ansi_escape_codes(raw_output)

        # 4.判断是否获取控制台记录
        console_records = self.get_console_records(session_id) if console else []

        return ShellReadResult(
            session_id=session_id,
            output=clean_output,
            console_records=console_records,
        )

    async def exec_command(
        self,
        session_id: str,
        exec_dir: str | None,
        command: str,
    ) -> ShellExecuteResult:
        """传递会话id+执行目录+命令在沙箱中执行后返回"""
        # 1.记录日志并判断执行目录是否存在
        logger.info("正在会话 %s 中执行命令: %s", session_id, command)
        if not exec_dir or exec_dir == "":
            exec_dir = str(await AsyncPath.home())
        if not await AsyncPath(exec_dir).exists():
            logger.error("当前目录不存在: %s", exec_dir)
            raise ShellCommandNotStartedException(f"当前目录不存在: {exec_dir}")

        try:
            await self._ensure_session_capacity()
            self._touch_session(session_id)

            # 2.格式化生成ps1格式
            ps1 = self._format_ps1(exec_dir)

            # 3.判断当前Shell会话是否存在
            if session_id not in self.active_shells:
                # 4.创建一个新的进程
                logger.debug("创建一个新的Shell会话: %s", session_id)
                process = await self._spawn(exec_dir, command)
                self.active_shells[session_id] = Shell(
                    process=process,
                    exec_dir=exec_dir,
                    output="",
                    console_records=[ConsoleRecord(ps1=ps1, command=command, output="")],
                )

                # 5.创建后台任务来运行输出读取器
                self._start_reader_task(session_id, process)
            else:
                # 6.该会话已存在则读取数据
                logger.debug("使用现有的Shell会话: %s", session_id)
                shell = self.active_shells[session_id]
                old_process = shell.process

                # 7.判断旧进程是否还在运行，如果是则先停止旧进程在执行新命令
                if old_process.returncode is None:
                    logger.debug("正在终止会话中的上一个进程: %s", session_id)
                    try:
                        # 8.结束旧进程并优雅等待1s
                        old_process.terminate()
                        await asyncio.wait_for(old_process.wait(), timeout=1)
                    except (OSError, RuntimeError, ValueError) as e:
                        # 9.结束旧进程出现错误并记录日志调用kill强制关闭进程
                        logger.warning("强制终止Shell会话中的进程 %s 失败: %s", session_id, e)
                        old_process.kill()
                await self._cancel_reader(old_process)

                # 10.关闭之后创建一个新的进程
                process = await self._spawn(exec_dir, command)

                # 11.更新会话信息
                shell.process = process
                shell.exec_dir = exec_dir
                shell.output = ""
                shell.console_records.append(ConsoleRecord(ps1=ps1, command=command, output=""))

                # 12.创建后台任务来运行输出读取器
                self._start_reader_task(session_id, process)

            try:
                # 13.尝试等待子进程执行(最多等待5s)
                logger.debug("正在等待会话中的进程完成: %s", session_id)
                wait_result = await self.wait_process(session_id, seconds=_EXEC_WAIT_SECONDS)

                # 14.判断返回代码是否非空(已结束)则同步返回执行结果
                if wait_result.returncode is not None:
                    # 15.记录日志并查看结果
                    logger.debug("Shell会话进程已结束, 代码: %s", wait_result.returncode)
                    view_result = await self.read_shell_output(session_id)

                    return ShellExecuteResult(
                        session_id=session_id,
                        command=command,
                        status="completed",
                        returncode=wait_result.returncode,
                        output=view_result.output,
                    )
            except BadRequestException as _:
                # 16.等待超时，记录日志不做额外处理让命令在后台继续运行
                logger.warning("进程在会话超时后仍在运行: %s", session_id)
            except (OSError, RuntimeError, ValueError) as e:
                # 17.其他异常忽略并让程序继续进行
                logger.warning("等待进程时出现异常: %s", e)

            # 18.返回正在等待Shell执行结果
            return ShellExecuteResult(
                session_id=session_id,
                command=command,
                status="running",
            )
        except (OSError, RuntimeError, ValueError) as e:
            # 19.执行过程中出现异常并记录日志后返回自定义异常
            logger.exception("命令执行失败")
            raise AppException(
                msg=f"命令执行失败: {e!s}", data={"session_id": session_id, "command": command}
            ) from e

    async def write_shell_input(
        self, session_id: str, input_text: str, press_enter: bool
    ) -> ShellWriteResult:
        """根据传递的数据向指定子进程写入数据"""
        # 1.判断下传递的会话是否存在
        logger.debug("写入Shell会话中的子进程: %s, 是否按下回车键: %s", session_id, press_enter)
        if session_id not in self.active_shells:
            logger.error("Shell会话不存在: %s", session_id)
            raise NotFoundException(f"Shell会话不存在: {session_id}")

        # 2.获取会话和子进程
        shell = self.active_shells[session_id]
        process = shell.process

        try:
            # 3.检查子进程是否结束
            if process.returncode is not None:
                logger.error("子进程已结束, 无法写入输入: %s", session_id)
                raise BadRequestException("子进程已结束, 无法写入输入")

            # 4.ubuntu系统统一使用utf-8与\n
            encoding = "utf-8"
            line_ending = "\n"

            # 5.准备要发送的内容
            text_to_send = input_text
            if press_enter:
                text_to_send += line_ending

            # 6.将字符串编码为字节流(发送给进程使用)
            input_data = text_to_send.encode(encoding)

            # 7.记录日志/输出(直接使用原始字符串，不从input_data编码，避免编码不统一的情况)
            log_text = input_text + ("\n" if press_enter else "")
            shell.output += log_text
            if shell.console_records:
                shell.console_records[-1].output += log_text

            # 8.向子进程写入数据
            process.stdin.write(input_data)
            await process.stdin.drain()

            # 9.记录日志并返回写入结果
            logger.info("成功向子进程写入数据")
            return ShellWriteResult(status="success")
        except UnicodeError as e:
            # 10.捕获编码异常
            logger.error("编码错误: %s", e)
            raise AppException(f"编码错误: {e!s}") from e
        except (OSError, RuntimeError, ValueError) as e:
            # 11.捕获通用异常
            logger.error("向子进程写入数据出错: %s", e)
            raise AppException(f"向子进程写入数据出错: {e!s}") from e

    async def kill_process(self, session_id: str) -> ShellKillResult:
        """根据传递的Shell会话id关闭对应进程"""
        # 1.判断下传递的会话是否存在
        logger.debug("正在终止会话中的进程: %s", session_id)
        if session_id not in self.active_shells:
            logger.error("Shell会话不存在: %s", session_id)
            raise NotFoundException(f"Shell会话不存在: {session_id}")

        # 2.获取会话和子进程
        shell = self.active_shells[session_id]
        process = shell.process

        try:
            # 3.检查子进程是否还在运行
            if process.returncode is None:
                # 4.记录日志并尝试先优雅的关闭（整个进程组）
                logger.info("尝试优雅终止进程: %s", session_id)
                _signal_group(process, signal.SIGTERM)

                try:
                    # 5.等待3秒时间
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError as _:
                    # 6.优雅关闭失败，则强制关闭整个进程组
                    logger.warning("尝试强制关闭进程: %s", session_id)
                    _signal_group(process, signal.SIGKILL)
                    await asyncio.wait_for(process.wait(), timeout=3)

                # 7.清理进程组中残留的子进程后返回关闭结果
                _signal_group(process, signal.SIGKILL)
                logger.info("进程已终止, 返回代码为: %s", process.returncode)
                return ShellKillResult(status="terminated", returncode=process.returncode)
            # 8.主进程已结束：仍清理同组残留的子进程
            _signal_group(process, signal.SIGKILL)
            logger.info("进程已终止, 返回代码为: %s", process.returncode)
            return ShellKillResult(status="already_terminated", returncode=process.returncode)
        except (OSError, RuntimeError, ValueError) as e:
            # 9.记录日志并抛出异常
            logger.exception("关闭进程失败")
            raise AppException(f"关闭进程失败: {e!s}") from e
