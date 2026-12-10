"""Team approver groups and the frozen self-approval fact on approval projections (Phase 4).

* ``approver_groups`` / ``approver_group_members``: team-private (RLS: the
  current team workspace, or system/admin), written and read by the API role
  only. A fresh install already created them from live metadata in 0001 with
  the broad product grants; those are narrowed here.
* ``execution_approval_projection.tier`` / ``self_approval_permitted``: the
  PolicyDecision an approval was requested under, read at decision time for
  approver eligibility. Nullable: approvals requested before they were
  recorded keep NULL (legacy rule). Projection grants cover added columns.
"""

import sqlalchemy as sa

from alembic import op

revision = "0054approver_groups"
down_revision = "0053patrol_remediation_policy"
branch_labels = None
depends_on = None

GROUPS = "approver_groups"
MEMBERS = "approver_group_members"
PROJECTION = "execution_approval_projection"


def upgrade():
    from app.infrastructure.models.approver_group import (
        ApproverGroupMemberORM,
        ApproverGroupORM,
    )
    from app.infrastructure.security.tenant_rls import (
        child_predicate,
        policy_statements,
        system_or_admin_predicate,
        team_root_predicate,
    )

    bind = op.get_bind()
    api, kernel = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),"
            "current_setting('app.execution_runtime_role')"
        )
    ).one()
    if not api or not kernel or api == kernel:
        raise RuntimeError("distinct runtime roles required")
    quote = bind.dialect.identifier_preparer.quote
    ApproverGroupORM.__table__.create(bind, checkfirst=True)
    ApproverGroupMemberORM.__table__.create(bind, checkfirst=True)
    roles = f"{quote(api)}, {quote(kernel)}"
    for table in (GROUPS, MEMBERS):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC, {roles}")
    # The kernel never decides approvals; only the API manages and reads groups.
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {GROUPS} TO {quote(api)}")
    op.execute(f"GRANT SELECT, INSERT, DELETE ON {MEMBERS} TO {quote(api)}")
    # Reads: the current team workspace; writes: system/admin only (the service
    # writes under a system scope after its OWNER/ADMIN check).
    for statement in policy_statements(
        GROUPS, select_predicate=team_root_predicate(), write_predicate=system_or_admin_predicate()
    ):
        op.execute(statement)
    for statement in policy_statements(
        MEMBERS,
        inherited_predicate=child_predicate(MEMBERS, GROUPS, "group_id", "id"),
        write_predicate=system_or_admin_predicate(),
    ):
        op.execute(statement)

    actual = {c["name"]: c for c in sa.inspect(bind).get_columns(PROJECTION)}
    for name, kind in (("tier", sa.String(8)), ("self_approval_permitted", sa.Boolean())):
        if name not in actual:
            op.add_column(PROJECTION, sa.Column(name, kind, nullable=True))
            continue
        found = actual[name]
        if not isinstance(found["type"], type(kind)) or not found["nullable"]:
            raise RuntimeError(f"unexpected approval projection shape: {name}")


def downgrade():
    op.drop_column(PROJECTION, "self_approval_permitted")
    op.drop_column(PROJECTION, "tier")
    op.execute(f"DROP TABLE IF EXISTS {MEMBERS}")
    op.execute(f"DROP TABLE IF EXISTS {GROUPS}")
