import difflib
import hashlib

from app.domain.execution.preview import PREVIEW_BODY_MAX_BYTES, PreviewBody, PreviewUnavailable
from app.domain.external.sandbox import Sandbox
from app.domain.models.tool_result import ToolResult

from .base import BaseTool, tool
from .capability_policy import CODE_READ, WORKSPACE_WRITE
from .untrusted import fence_untrusted_tool_result

# Largest current file a write preview reads (characters); larger: unavailable.
PREVIEW_READ_LIMIT = 1_000_000
# Characters of the unified diff kept in the stored preview body.
_PREVIEW_DIFF_LIMIT = PREVIEW_BODY_MAX_BYTES // 2


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _file_diff(tool_name: str, filepath: str, before: str | None, after: str) -> PreviewBody:
    """The typed file-diff preview. The digest pins before/after content hashes."""
    lines = list(
        difflib.unified_diff(
            (before or "").splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=filepath if before is not None else "/dev/null",
            tofile=filepath,
        )
    )
    diff = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return PreviewBody(
        kind="diff",
        summary=f"{tool_name} {filepath}: +{added} -{removed} lines\n{diff}",
        body={
            "type": "file_diff",
            "path": filepath,
            "existed": before is not None,
            "before_sha256": _sha256(before) if before is not None else None,
            "after_sha256": _sha256(after),
            "diff": diff[:_PREVIEW_DIFF_LIMIT],
            "diff_truncated": len(diff) > _PREVIEW_DIFF_LIMIT,
        },
    )


class FileTool(BaseTool):
    """文件工具箱"""

    name: str = "file"

    def __init__(self, sandbox: Sandbox) -> None:
        """构造函数，完成文件工具箱初始化"""
        super().__init__()
        self.sandbox = sandbox

    @tool(
        name="read_file",
        description="读取文件内容。用于检查文件内容、分析日志或读取配置文件。长文档可用 start_line/end_line 分页，或增大 max_length。",
        parameters={
            "filepath": {"type": "string", "description": "要读取文件的绝对路径"},
            "start_line": {
                "type": "integer",
                "description": "(可选)读取的起始行, 索引从 0 开始",
            },
            "end_line": {
                "type": "integer",
                "description": "(可选)结束行号, 不包含该行",
            },
            "sudo": {
                "type": "boolean",
                "description": "(可选)是否使用 sudo 权限",
            },
            "max_length": {
                "type": "integer",
                "description": "(可选)读取文件内容的最大长度, 默认为50000",
            },
        },
        required=["filepath"],
        policy=CODE_READ,
    )
    async def read_file(
        self,
        filepath: str,
        start_line: int | None = None,
        end_line: int | None = None,
        sudo: bool | None = False,
        max_length: int = 50000,
    ) -> ToolResult:
        """传递文件路径读取沙箱中的文件内容（文件内容为不可信内容，统一包裹横幅）"""
        return fence_untrusted_tool_result(
            await self.sandbox.read_file(
                filepath=filepath,
                start_line=start_line,
                end_line=end_line,
                sudo=sudo,
                max_length=max_length,
            ),
            fields=True,
        )

    @tool(
        name="write_file",
        description="对文件进行覆盖或追加写入。用于创建新文件、追加内容或修改现有文件。",
        parameters={
            "filepath": {"type": "string", "description": "要写入文件的绝对路径"},
            "content": {"type": "string", "description": "要写入的文本内容"},
            "append": {"type": "boolean", "description": "(可选)是否使用追加模式"},
            "leading_newline": {
                "type": "boolean",
                "description": "(可选)是否添加前置换行符, 在内容开头",
            },
            "trailing_newline": {
                "type": "boolean",
                "description": "(可选)是否添加后置换行符, 在内容结尾",
            },
            "sudo": {"type": "boolean", "description": "(可选)是否使用 sudo 权限"},
        },
        required=["filepath", "content"],
        policy=WORKSPACE_WRITE,
        preview_capability="diff",
    )
    async def write_file(
        self,
        filepath: str,
        content: str,
        append: bool | None = False,
        leading_newline: bool | None = False,
        trailing_newline: bool | None = False,
        sudo: bool | None = False,
    ) -> ToolResult:
        return fence_untrusted_tool_result(
            await self.sandbox.write_file(
                filepath=filepath,
                content=content,
                append=append,
                leading_newline=leading_newline,
                trailing_newline=trailing_newline,
                sudo=sudo,
            ),
            fields=True,
        )

    @tool(
        name="replace_in_file",
        description="在文件中替换指定的字符串。用于更新文件中的特定内容或修复代码中的错误。",
        parameters={
            "filepath": {"type": "string", "description": "要执行替换操作的文件的绝对路径"},
            "old_str": {"type": "string", "description": "要被替换的原始字符串"},
            "new_str": {"type": "string", "description": "用于替换的新字符串"},
            "sudo": {"type": "boolean", "description": "(可选)是否使用 sudo 权限"},
        },
        required=["filepath", "old_str", "new_str"],
        policy=WORKSPACE_WRITE,
        preview_capability="diff",
    )
    async def replace_in_file(
        self, filepath: str, old_str: str, new_str: str, sudo: bool | None = False
    ) -> ToolResult:
        return fence_untrusted_tool_result(
            await self.sandbox.replace_in_file(
                filepath=filepath,
                old_str=old_str,
                new_str=new_str,
                sudo=sudo,
            ),
            fields=True,
        )

    def preview_reads(self, tool_name: str, arguments: dict) -> tuple[str, dict] | None:
        """Both write previews read the target file exactly as ``read_file`` would."""
        if tool_name not in {"write_file", "replace_in_file"}:
            return None
        return "read_file", {
            "filepath": arguments.get("filepath"),
            "sudo": bool(arguments.get("sudo") or False),
        }

    async def _current(self, filepath: str, sudo: bool | None) -> str | None:
        """The file's current content (None: absent). Read-only sandbox calls."""
        exists = await self.sandbox.check_file_exists(filepath)
        if not exists.success or not isinstance(exists.data, dict):
            raise PreviewUnavailable("file_state_unreadable")
        if not exists.data.get("exists"):
            return None
        read = await self.sandbox.read_file(
            filepath=filepath, sudo=bool(sudo), max_length=PREVIEW_READ_LIMIT
        )
        data = read.data if read.success else None
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise PreviewUnavailable("file_state_unreadable")
        if data.get("truncated"):
            raise PreviewUnavailable("file_too_large")
        return data["content"]

    async def preview_write_file(
        self,
        filepath: str,
        content: str,
        append: bool | None = False,
        leading_newline: bool | None = False,
        trailing_newline: bool | None = False,
        sudo: bool | None = False,
    ) -> PreviewBody:
        """Dry run of ``write_file``: the diff it would apply (same newline rules)."""
        before = await self._current(filepath, sudo)
        written = ("\n" if leading_newline else "") + content + ("\n" if trailing_newline else "")
        after = (before or "") + written if append else written
        return _file_diff("write_file", filepath, before, after)

    async def preview_replace_in_file(
        self, filepath: str, old_str: str, new_str: str, sudo: bool | None = False
    ) -> PreviewBody:
        """Dry run of ``replace_in_file`` (every occurrence, as the sandbox replaces)."""
        if not old_str:
            raise PreviewUnavailable("replace_target_empty")
        before = await self._current(filepath, sudo)
        if before is None:
            raise PreviewUnavailable("file_missing")
        if old_str not in before:
            # The send would change nothing: no diff to approve.
            raise PreviewUnavailable("replace_target_absent")
        after = before.replace(old_str, new_str)
        return _file_diff("replace_in_file", filepath, before, after)

    @tool(
        name="search_in_file",
        description="在文件内容中搜索匹配的文本。用于查找文件中的特定内容或模式。",
        parameters={
            "filepath": {"type": "string", "description": "要进行搜索的文件的绝对路径"},
            "regex": {"type": "string", "description": "用于匹配的正则表达式模式"},
            "sudo": {"type": "boolean", "description": "(可选)是否使用 sudo 权限"},
        },
        required=["filepath", "regex"],
        policy=CODE_READ,
    )
    async def search_in_file(
        self, filepath: str, regex: str, sudo: bool | None = False
    ) -> ToolResult:
        return fence_untrusted_tool_result(
            await self.sandbox.search_in_file(
                filepath=filepath,
                regex=regex,
                sudo=sudo,
            ),
            fields=True,
        )

    @tool(
        name="find_files",
        description="在指定目录中根据名称模式查找文件。用于定位具有特定命名模式的文件。",
        parameters={
            "dir_path": {"type": "string", "description": "要搜索的目录的绝对路径"},
            "glob_pattern": {"type": "string", "description": "使用 glob 语法通配符的文件名模式"},
        },
        required=["dir_path", "glob_pattern"],
        policy=CODE_READ,
    )
    async def find_files(self, dir_path: str, glob_pattern: str) -> ToolResult:
        return fence_untrusted_tool_result(
            await self.sandbox.find_files(
                dir_path=dir_path,
                glob_pattern=glob_pattern,
            ),
            fields=True,
        )
