"""Platform file previews (P4-04): ``write_file``/``replace_in_file`` dry runs.

The preview reads the sandbox's current file and returns a unified diff; it
never writes. The digest pins the before/after content, so an external change
to the file changes it.
"""

import pytest

from app.domain.execution.preview import PreviewUnavailable
from app.domain.models.tool_result import ToolResult
from app.domain.services.tools.file import FileTool

PATH = "/workspace/app.py"
BEFORE = "print('old line')\nkeep = 1\n"


class _Sandbox:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = dict(files)
        self.writes: list[str] = []

    async def check_file_exists(self, filepath):
        return ToolResult(
            success=True, data={"filepath": filepath, "exists": filepath in self.files}
        )

    async def read_file(self, filepath, start_line=None, end_line=None, sudo=False, max_length=0):
        content = self.files[filepath]
        return ToolResult(
            success=True,
            data={"content": content[:max_length], "truncated": len(content) > max_length},
        )

    async def write_file(self, **arguments):
        self.writes.append("write_file")
        return ToolResult(success=True)

    async def replace_in_file(self, **arguments):
        self.writes.append("replace_in_file")
        return ToolResult(success=True)


@pytest.mark.asyncio
async def test_write_file_preview_diff_contains_added_and_removed_lines():
    sandbox = _Sandbox({PATH: BEFORE})
    tool = FileTool(sandbox)

    body = await tool.preview("write_file", filepath=PATH, content="print('new line')\nkeep = 1\n")

    assert body.kind == "diff"
    diff = body.body["diff"]
    assert "-print('old line')\n" in diff
    assert "+print('new line')\n" in diff
    assert " keep = 1\n" in diff
    assert body.body["existed"] is True
    assert body.summary.startswith(f"write_file {PATH}: +1 -1 lines")
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_write_file_preview_of_a_new_file_diffs_against_dev_null():
    tool = FileTool(_Sandbox({}))

    body = await tool.preview("write_file", filepath=PATH, content="a\nb\n")

    assert body.body["existed"] is False
    assert body.body["before_sha256"] is None
    assert "--- /dev/null" in body.body["diff"]
    assert "+a\n+b\n" in body.body["diff"]


@pytest.mark.asyncio
async def test_append_preview_keeps_existing_lines_and_adds_new_ones():
    tool = FileTool(_Sandbox({PATH: BEFORE}))

    body = await tool.preview(
        "write_file", filepath=PATH, content="tail = 2", append=True, trailing_newline=True
    )

    assert "+tail = 2\n" in body.body["diff"]
    assert "-" not in [line[:1] for line in body.body["diff"].splitlines()[2:]]


@pytest.mark.asyncio
async def test_replace_in_file_preview_diff_and_digest_follow_the_current_file():
    sandbox = _Sandbox({PATH: BEFORE})
    tool = FileTool(sandbox)
    arguments = {"filepath": PATH, "old_str": "old line", "new_str": "new line"}

    first = await tool.preview("replace_in_file", **arguments)
    assert "-print('old line')\n" in first.body["diff"]
    assert "+print('new line')\n" in first.body["diff"]
    assert first.digest == (await tool.preview("replace_in_file", **arguments)).digest

    sandbox.files[PATH] = BEFORE + "extra = 3\n"
    assert (await tool.preview("replace_in_file", **arguments)).digest != first.digest
    assert sandbox.writes == []


@pytest.mark.asyncio
async def test_replace_preview_without_the_target_text_is_unavailable():
    tool = FileTool(_Sandbox({PATH: BEFORE}))

    with pytest.raises(PreviewUnavailable) as raised:
        await tool.preview("replace_in_file", filepath=PATH, old_str="absent", new_str="x")

    assert raised.value.reason == "replace_target_absent"
