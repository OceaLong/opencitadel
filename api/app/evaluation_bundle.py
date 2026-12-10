"""Export or import an evaluation suite bundle (operator CLI).

Usage::

    python -m app.evaluation_bundle export --suite-version <uuid> --out <dir> --user <user_id> [--team <team_id>]
    python -m app.evaluation_bundle import --path <dir> --user <user_id> [--team <team_id>] [--request-id <id>]

The command acts as the named user in that user's personal scope, or in ``--team``
when given: the user must be active and (for a team) a member. Import requires the
same grant as creating a suite (``evaluation.manage``); export only read access.
A bundle directory holds ``bundle.json`` and ``objects/<sha256>``; ``import``
verifies every digest before writing and binds everything to the acting scope.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID, uuid4

from app.application.evaluation.bundle_service import BundleService
from app.application.services.capability_service import execution_grants
from app.domain.evaluation.bundle import BundleBusy
from app.domain.evaluation.errors import ImportInvalid
from app.domain.models.authorization import AuthorizationContext
from app.domain.models.scope import OwnerScope, Principal, WorkspaceContext
from app.domain.models.user import UserStatus
from core.config import load_deployment_settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.evaluation_bundle")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write bundle.json + objects/ for a suite version")
    export.add_argument("--suite-version", required=True, type=UUID)
    export.add_argument("--out", required=True, type=Path)
    imported = commands.add_parser("import", help="verify and import a bundle directory")
    imported.add_argument("--path", required=True, type=Path)
    imported.add_argument("--request-id", default=None)
    for command in (export, imported):
        command.add_argument("--user", required=True, help="acting user id")
        command.add_argument("--team", default=None, help="team scope (default: personal)")
    return parser


async def _principal(uow_factory, user_id: str, team_id: str | None) -> Principal:
    """The acting identity as stored now; evaluation authorization re-checks it."""
    async with uow_factory(AuthorizationContext.system("evaluation-bundle-cli")) as uow:
        user = await uow.user.get_by_id(user_id)
        if user is None or user.status != UserStatus.ACTIVE:
            raise PermissionError("evaluation principal unavailable")
        roles = {}
        if team_id:
            member = await uow.team.get_member(team_id, user_id)
            if member is None:
                raise PermissionError("evaluation membership unavailable")
            roles[team_id] = member.role
    return Principal(
        user_id=user.id,
        global_role=user.global_role,
        token_version=user.token_version,
        team_roles=roles,
    )


async def run(args, settings) -> int:
    from app.composition.evaluation import build_suite_service
    from app.composition.resources import open_process_resources
    from app.composition.shared import build_shared_services
    from app.composition.tasks import TaskSupervisor
    from app.runtime_role import ProcessRole

    async with open_process_resources(settings, ProcessRole.API) as resources:
        shared = build_shared_services(resources, supervisor=TaskSupervisor())
        principal = await _principal(shared.uow_factory, args.user, args.team)
        scope = (
            OwnerScope.team(args.user, args.team) if args.team else OwnerScope.personal(args.user)
        )
        grants = execution_grants(WorkspaceContext(principal=principal, scope=scope))
        required = "evaluation.manage" if args.command == "import" else "evaluation.read"
        if required not in grants:
            raise PermissionError("evaluation permission denied")
        authorization = AuthorizationContext.for_principal(principal, scope=scope)
        suites = build_suite_service(
            settings=settings, resources=resources, shared=shared, authorization=authorization
        )
        bundles = BundleService(
            shared.uow_factory, suites, shared.object_storage, shared.object_storage
        )
        if args.command == "export":
            manifest = await bundles.export(scope, principal, args.suite_version, args.out)
            result = {
                "fingerprint": manifest.suite.fingerprint,
                "membership_digest": manifest.dataset.membership_digest,
                "out": str(args.out),
            }
        else:
            imported = await bundles.import_(
                scope, principal, args.path, request_id=args.request_id or str(uuid4())
            )
            result = imported.model_dump(mode="json")
    print(json.dumps(result, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    try:
        code = asyncio.run(run(args, load_deployment_settings()))
    except ImportInvalid as error:
        # Fixed reason codes only; never bundle contents.
        print(json.dumps({"error": "bundle_invalid", "reason": str(error)}), file=sys.stderr)
        code = 2
    except BundleBusy:
        print(json.dumps({"error": "bundle_busy"}), file=sys.stderr)
        code = 4
    except PermissionError:
        print(json.dumps({"error": "permission_denied"}), file=sys.stderr)
        code = 3
    sys.exit(code)


if __name__ == "__main__":
    main()
