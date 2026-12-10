"""P3-11: ``GET /skills/{id}/export`` returns SKILL.md; import refuses unsafe documents."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.domain.errors import NotFoundError
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.skill import Skill
from app.domain.services.skills.skill_import import parse_skill_md

pytestmark = pytest.mark.asyncio

SKILL = Skill(
    id="sk-1",
    name="Notes",
    slug="notes",
    description="Writes notes",
    body="Do the thing.",
    allowed_tools=["read_file"],
    metadata={"version": "2"},
    license="MIT",
)


def _app(service) -> FastAPI:
    from app.interfaces.auth_dependencies import get_workspace_context
    from app.interfaces.endpoints.skill_routes import router
    from app.interfaces.errors.exception_handlers import register_exception_handlers
    from app.interfaces.service_dependencies import get_skill_service

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
        scope=OwnerScope.personal("user-1"), principal=Principal(user_id="user-1")
    )
    app.dependency_overrides[get_skill_service] = lambda: service
    return app


async def test_export_returns_markdown_that_imports_back():
    service = AsyncMock()
    service.get_skill = AsyncMock(return_value=SKILL)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(_app(service)), base_url="http://test"
    ) as client:
        response = await client.get("/skills/sk-1/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "SKILL.md" in response.headers["content-disposition"]
    imported = parse_skill_md(response.text)
    assert (imported.name, imported.allowed_tools, imported.metadata, imported.license) == (
        "Notes",
        ["read_file"],
        {"version": "2"},
        "MIT",
    )
    assert service.get_skill.await_args.kwargs["scope"].user_id == "user-1"


async def test_export_of_an_invisible_skill_is_not_found():
    service = AsyncMock()
    service.get_skill = AsyncMock(side_effect=NotFoundError("Skill[x]不存在"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(_app(service)), base_url="http://test"
    ) as client:
        response = await client.get("/skills/x/export")
    assert response.status_code == 404


async def test_import_with_yaml_aliases_is_a_bad_request():
    from app.application.services.skill_service import SkillService

    service = AsyncMock()

    async def import_from_markdown(content, **_kwargs):
        return await SkillService.import_from_markdown(service, content, **_kwargs)

    service.import_from_markdown = import_from_markdown
    service.create_skill = AsyncMock(side_effect=AssertionError("must not create"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(_app(service)), base_url="http://test"
    ) as client:
        response = await client.post(
            "/skills/import",
            json={"content": "---\nname: x\nmetadata:\n  a: &a [1]\n  b: *a\n---\nbody"},
        )
    assert response.status_code == 400
