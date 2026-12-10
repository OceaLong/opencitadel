"""MCP input requests of a Run: list and answer (P3-10).

A server-initiated request (MCP elicitation) waits in the tool invocation
until the Run's requester -- or, in a team, a team owner/admin -- answers it
here. Requests are read and answered only within the caller's workspace scope.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, JsonValue

from app.application.ports.mcp_ports import McpInputAnswer
from app.domain.models.scope import WorkspaceContext
from app.interfaces.auth_dependencies import get_workspace_context, require_non_auditor
from app.interfaces.schemas.base import Response
from app.interfaces.service_dependencies import get_input_request_store

router = APIRouter(tags=["Execution input requests"])
_BASE = "/execution-runs/{run_id}/input-requests"


class InputRequestView(BaseModel):
    """One request as shown to the requester (sanitized server text, no answer content)."""

    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    run_id: UUID
    invocation_id: UUID
    activity_id: UUID
    server: str
    kind: Literal["elicitation"]
    status: Literal["pending", "answered", "expired"]
    message: str
    requested_schema: dict[str, JsonValue]
    choices: list[str]
    created_at: datetime
    expires_at: datetime
    answered_at: datetime | None = None


class InputRequestListResponse(BaseModel):
    items: list[InputRequestView]


class InputRequestAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "decline", "cancel"]
    content: dict[str, JsonValue] | None = None


@router.get(_BASE, response_model=Response[InputRequestListResponse])
async def list_input_requests(
    run_id: UUID,
    status: Literal["pending", "answered", "expired"] | None = Query(default=None),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    store=Depends(get_input_request_store),
):
    items = await store.list_for_run(ctx.scope, run_id, status=status)
    return Response.success(InputRequestListResponse(items=items))


@router.post(
    _BASE + "/{request_id}/commands/answer",
    response_model=Response[InputRequestView],
    dependencies=[Depends(require_non_auditor)],
)
async def answer_input_request(
    run_id: UUID,
    request_id: UUID,
    body: InputRequestAnswerRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    store=Depends(get_input_request_store),
):
    answer = McpInputAnswer(action=body.action, content=body.content)
    return Response.success(
        await store.answer(ctx.scope, ctx.principal, run_id, request_id, answer)
    )
