"""0063run_grant_claims: frozen SQL equal to the live greenfield builders; ACL."""

import ast
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text

from app.infrastructure.security import tenant_rls
from app.infrastructure.security.run_grant_authorization import RUN_GRANT_VALID_FUNCTION

PATH = Path("alembic/versions/0063run_grant_claims.py")


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0063", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0063_is_frozen_and_imports_no_live_builder():
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(PATH.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert imported == {"sqlalchemy", "alembic"}


def test_frozen_sql_equals_the_greenfield_builders_at_this_revision():
    """Pinned to revision 0063: the live builders serve the 0001 greenfield
    path and must produce exactly 0063's frozen SQL. When a later revision
    changes them, that revision freezes its own SQL and this test is pinned to
    the builders' state as of 0063 (compare against a saved copy instead)."""
    migration = _migration()
    # 0064delegations / 0065run_plans / 0066mcp_input_requests add
    # execution_delegations / execution_run_plans / execution_mcp_input_requests
    # with these same policies.
    assert set(migration.TABLES) == tenant_rls.EXECUTION_ROOT_TABLES - {
        "execution_delegations",
        "execution_run_plans",
        "execution_mcp_input_requests",
    }
    assert migration.FUNCTION.strip() == RUN_GRANT_VALID_FUNCTION.strip()
    for table in migration.TABLES:
        assert migration.statements(table, grant=True) == (
            tenant_rls.execution_root_policy_statements(table)
        )
        assert migration.statements(table, grant=False) == tenant_rls.policy_statements(table)


@pytest.mark.usefixtures("postgres_integration")
async def test_only_the_runtime_roles_execute_the_function():
    from tests.app.execution_test_support import execution_admin_session

    signature = "public.opencitadel_run_grant_valid(text,text)"
    async with execution_admin_session() as session:
        acl = await session.scalar(
            text("SELECT proacl::text FROM pg_proc WHERE oid = CAST(:f AS regprocedure)"),
            {"f": signature},
        )
        assert acl is not None
        # No PUBLIC entry ("=X/owner").
        assert not any(entry.startswith("=") for entry in acl.strip("{}").split(","))
        for role, allowed in (
            ("opencitadel_execution_api", True),
            ("opencitadel_execution_kernel", True),
            ("pg_monitor", False),
        ):
            assert (
                await session.scalar(
                    text(
                        "SELECT has_function_privilege(:role, CAST(:f AS regprocedure), 'EXECUTE')"
                    ),
                    {"role": role, "f": signature},
                )
            ) is allowed
