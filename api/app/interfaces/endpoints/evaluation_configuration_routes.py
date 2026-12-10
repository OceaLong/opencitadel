"""Scoped configuration/rubric/suite CRUD and immutable publication, without admission."""

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.application.evaluation.bundle_service import (
    ADMISSION,
    BundleService,
    read_bundle_archive,
    write_bundle_archive,
)
from app.application.evaluation.discovery import BuiltinToolChoice
from app.application.evaluation.environment_authority import EnvironmentPreflightAuthority
from app.application.evaluation.preflight import PreflightResult, PreflightService
from app.application.evaluation.recording_authority import RecordingPreflightAuthority
from app.application.evaluation.suite_service import ConfigurationPage, SuiteService
from app.domain.errors import AppException
from app.domain.evaluation.bundle import MAX_ARCHIVE_BYTES, BundleBusy, ImportedSuite
from app.domain.evaluation.errors import ImportInvalid
from app.domain.models.scope import WorkspaceContext
from app.interfaces.auth_dependencies import get_workspace_context
from app.interfaces.endpoints.evaluation_dataset_routes import DatasetRoute, authorize
from app.interfaces.schemas.base import Response
from app.interfaces.schemas.evaluation_configuration import (
    CreateConfigurationRequest,
    PreflightRequest,
    PublicConfigurationDraft,
    PublicVersion,
    PublishConfigurationRequest,
    UpdateConfigurationRequest,
    public_version,
)
from app.interfaces.schemas.execution_view import READ_RESPONSES
from app.interfaces.service_dependencies import get_environment_service, get_suite_service

Collection = Literal["configs", "rubrics", "suites"]
router = APIRouter(
    prefix="/evaluation",
    tags=["Evaluation configurations"],
    route_class=DatasetRoute,
    responses=READ_RESPONSES,
)


def get_bundle_service(service: SuiteService = Depends(get_suite_service)) -> BundleService:
    objects = service.datasets.objects
    return BundleService(service.uow_factory, service, objects, objects)


def _bundle_error(status, code, reason=None):
    return AppException(
        code=status,
        status_code=status,
        msg=code,
        error_key="executionErrors.invalid_argument",
        data={"code": code, **({"reason": reason} if reason else {})},
    )


@router.get(
    "/suite/versions/{version_id}/bundle",
    response_class=FileResponse,
    responses={200: {"content": {"application/zip": {}}, "description": "Suite bundle zip"}},
)
async def export_bundle(
    version_id: UUID,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    bundles: BundleService = Depends(get_bundle_service),
):
    authorize(ctx)
    try:
        # The slot covers export and zipping: at most N bundle working sets per process.
        with ADMISSION.slot():
            archive, workdir = await _export_archive(bundles, ctx, version_id)
    except BundleBusy as error:
        raise _bundle_error(429, "bundle_busy") from error
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=f"suite-{version_id}.zip",
        background=BackgroundTask(shutil.rmtree, workdir, ignore_errors=True),
    )


async def _export_archive(bundles, ctx, version_id):
    workdir = Path(tempfile.mkdtemp(prefix="opencitadel-bundle-"))
    try:
        await bundles.export(ctx.scope, ctx.principal, version_id, workdir / "bundle")
        archive = workdir / "bundle.zip"
        await asyncio.to_thread(write_bundle_archive, workdir / "bundle", archive)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return archive, workdir


@router.post(
    "/suite/bundles/import",
    response_model=Response[ImportedSuite],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def import_bundle(
    request: Request,
    request_id: str = Query(min_length=1, max_length=255),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    bundles: BundleService = Depends(get_bundle_service),
):
    authorize(ctx, True)
    # The body limit holds before the upload is read: declared size first, then streamed.
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise _bundle_error(400, "invalid_argument")
        if int(declared) > MAX_ARCHIVE_BYTES:
            raise _bundle_error(413, "bundle_too_large")
    try:
        # Taken before any body byte is read and held through upload, extract and import.
        with ADMISSION.slot():
            result = await _import_upload(request, request_id, ctx, bundles)
    except ImportInvalid as error:
        raise _bundle_error(400, "bundle_invalid", str(error)) from error
    except BundleBusy as error:
        raise _bundle_error(429, "bundle_busy") from error
    return Response(data=result)


async def _import_upload(request, request_id, ctx, bundles):
    workdir = Path(tempfile.mkdtemp(prefix="opencitadel-bundle-"))
    try:
        target = workdir / "bundle"
        target.mkdir()
        with tempfile.TemporaryFile(dir=workdir) as upload:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > MAX_ARCHIVE_BYTES:
                    raise _bundle_error(413, "bundle_too_large")
                upload.write(chunk)
            upload.seek(0)
            await asyncio.to_thread(read_bundle_archive, upload, target)
        return await bundles.import_(ctx.scope, ctx.principal, target, request_id=request_id)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@router.get("/config-options/tools", response_model=Response[list[BuiltinToolChoice]])
async def builtin_choices(
    mode: Literal["ask", "agent"] = "agent",
    skill_id: str | None = None,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx)
    return Response(
        data=await service.builtin_choices(ctx.scope, ctx.principal, mode=mode, skill_id=skill_id)
    )


@router.post("/batches/preflight", response_model=Response[PreflightResult])
async def preflight(
    payload: PreflightRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
    environments=Depends(get_environment_service),
):
    authorize(ctx, True)
    return Response(
        data=await PreflightService(
            service,
            ctx.principal,
            recordings=RecordingPreflightAuthority(),
            environments=EnvironmentPreflightAuthority(
                environments.registry, ceiling=environments.ceiling
            ),
        ).check(ctx.scope, payload.suite_version)
    )


@router.get("/{collection}/versions", response_model=Response[ConfigurationPage])
async def list_versions(
    collection: Collection,
    entity_id: UUID | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx)
    return Response(
        data=await service.list(
            ctx.scope,
            ctx.principal,
            collection[:-1],
            versions=True,
            cursor=cursor,
            limit=limit,
            entity_id=entity_id,
        )
    )


@router.get("/{collection}/versions/{version_id}", response_model=Response[PublicVersion])
async def get_version(
    collection: Collection,
    version_id: UUID,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx)
    return Response(
        data=public_version(
            await service.get_version(ctx.scope, ctx.principal, collection[:-1], version_id)
        )
    )


@router.get("/{collection}", response_model=Response[ConfigurationPage])
async def list_drafts(
    collection: Collection,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx)
    return Response(
        data=await service.list(
            ctx.scope, ctx.principal, collection[:-1], cursor=cursor, limit=limit
        )
    )


@router.post("/{collection}", response_model=Response[PublicConfigurationDraft])
async def create(
    collection: Collection,
    payload: CreateConfigurationRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx, True)
    return Response(
        data=await service.create(
            ctx.scope, ctx.principal, kind=collection[:-1], **payload.model_dump(mode="json")
        )
    )


@router.get("/{collection}/{entity_id}", response_model=Response[PublicConfigurationDraft])
async def get_draft(
    collection: Collection,
    entity_id: UUID,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx)
    return Response(
        data=await service.get_draft(ctx.scope, ctx.principal, collection[:-1], entity_id)
    )


@router.patch("/{collection}/{entity_id}", response_model=Response[PublicConfigurationDraft])
async def update(
    collection: Collection,
    entity_id: UUID,
    payload: UpdateConfigurationRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx, True)
    return Response(
        data=await service.update(
            ctx.scope,
            ctx.principal,
            kind=collection[:-1],
            entity_id=entity_id,
            **payload.model_dump(mode="json"),
        )
    )


@router.delete("/{collection}/{entity_id}", response_model=Response[PublicConfigurationDraft])
async def delete(
    collection: Collection,
    entity_id: UUID,
    payload: PublishConfigurationRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx, True)
    return Response(
        data=await service.delete(
            ctx.scope,
            ctx.principal,
            kind=collection[:-1],
            entity_id=entity_id,
            **payload.model_dump(),
        )
    )


@router.post("/{collection}/{entity_id}/publish", response_model=Response[PublicVersion])
async def publish(
    collection: Collection,
    entity_id: UUID,
    payload: PublishConfigurationRequest,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    service: SuiteService = Depends(get_suite_service),
):
    authorize(ctx, True)
    return Response(
        data=public_version(
            await service.publish(
                ctx.scope,
                ctx.principal,
                kind=collection[:-1],
                entity_id=entity_id,
                **payload.model_dump(),
            )
        )
    )
