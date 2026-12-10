"""Kernel read on approver groups for approval escalation (Phase 4).

The kernel's outbox dispatcher delivers ``ApprovalEscalated`` at the
``approver_group`` level to the members of the Run team's approver groups, so
the execution-kernel role gets ``SELECT`` -- and nothing else -- on
``approver_groups`` and ``approver_group_members``. Writes stay API-only.

RLS is unchanged: the kernel runs in the system authorization mode, which the
0054 select predicates already admit (``team_root_predicate`` and the member
table's parent-row predicate both include system/admin).
"""

import sqlalchemy as sa

from alembic import op

revision = "0056approver_groups_kernel_read"
down_revision = "0055approval_quorum"
branch_labels = None
depends_on = None

TABLES = ("approver_groups", "approver_group_members")


def _kernel_role() -> str:
    bind = op.get_bind()
    kernel = bind.execute(sa.text("SELECT current_setting('app.execution_runtime_role')")).scalar()
    if not kernel:
        raise RuntimeError("execution runtime role required")
    return bind.dialect.identifier_preparer.quote(kernel)


def upgrade():
    kernel = _kernel_role()
    for table in TABLES:
        op.execute(f"GRANT SELECT ON {table} TO {kernel}")


def downgrade():
    kernel = _kernel_role()
    for table in TABLES:
        op.execute(f"REVOKE SELECT ON {table} FROM {kernel}")
