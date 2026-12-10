"""T2 quorum: projected progress and the authoritative voter read (Phase 4).

* ``execution_approval_projection.quorum_required``: distinct approvals the
  request needs (``governance.quorum`` for a T2, else 1).
* ``execution_approval_projection.quorum_approvers``: approvals counted so far
  while the request is pending (``ApprovalQuorumProgress``), as a JSON array
  of user ids. Display only.
* ``public.opencitadel_approval_quorum(scope, run, approval)``: the earlier
  votes the decide path re-checks, read from the formal event stream (the
  approvers of the latest ``ApprovalQuorumProgress`` after the request) plus
  approved decisions still in the command inbox -- never from the
  asynchronous projection -- with each voter's current global role and
  status. Same signed-scope guard as ``opencitadel_approval_subject``; API
  role only.

Both columns are nullable: rows projected before this revision keep NULL
(one approval, no votes). A fresh install already created them from live
metadata in 0001; then only their shape is checked.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0055approval_quorum"
down_revision = "0054approver_groups"
branch_labels = None
depends_on = None

PROJECTION = "execution_approval_projection"
SIGNATURE = "public.opencitadel_approval_quorum(text,uuid,uuid)"

AUTH = """
public.opencitadel_authorization_valid()
AND ((current_setting('app.auth_mode',true)='user' AND scope_value=
  CASE WHEN COALESCE(current_setting('app.team_id',true),'')<>''
    THEN 'team:'||current_setting('app.team_id',true)
    ELSE 'user:'||current_setting('app.user_id',true) END)
  OR (current_setting('app.auth_mode',true)='system'
    AND current_setting('app.system_actor',true)='execution-kernel'))
"""

FUNCTION = f"""
CREATE FUNCTION {SIGNATURE.replace("(text,uuid,uuid)", "")}(
  scope_value text, run_value uuid, approval_value uuid
)
RETURNS TABLE(user_id text, global_role text, status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 WITH requested AS (
   SELECT max(e.stream_version) AS version FROM public.execution_events e
   WHERE e.owner_scope_key=scope_value AND e.stream_type='run' AND e.stream_id=run_value::text
     AND ((e.event_type='ApprovalRequested'
           AND e.public_payload->>'approval_id'=approval_value::text)
       OR (e.event_type='ApprovalBatchRequested'
           AND e.public_payload->'subjects' @> jsonb_build_array(
             jsonb_build_object('approval_id', approval_value::text))))
     AND {AUTH}
 ), recorded AS (
   SELECT jsonb_array_elements_text(p.public_payload->'approvers') AS voter FROM (
     SELECT e.public_payload FROM public.execution_events e, requested r
     WHERE e.owner_scope_key=scope_value AND e.stream_type='run'
       AND e.stream_id=run_value::text AND e.stream_version > r.version
       AND e.event_type='ApprovalQuorumProgress'
       AND e.public_payload->>'approval_id'=approval_value::text
     ORDER BY e.stream_version DESC LIMIT 1
   ) p
 ), in_flight AS (
   SELECT c.payload->>'actor_user_id' AS voter
   FROM public.execution_command_inbox c, requested r
   WHERE r.version IS NOT NULL AND c.stream_type='run' AND c.stream_id=run_value::text
     AND c.status IN ('received','processing')
     AND ((c.command_type='DecideApproval'
           AND c.payload->>'approval_id'=approval_value::text
           AND c.payload->>'decision'='approved')
       OR (c.command_type='DecideApprovalBatch'
           AND c.payload->'decisions' @> jsonb_build_array(jsonb_build_object(
             'approval_id', approval_value::text, 'decision', 'approved'))))
 )
 SELECT v.voter, u.global_role::text, u.status::text
 FROM (SELECT voter FROM recorded UNION SELECT voter FROM in_flight) v
 LEFT JOIN public.users u ON u.id=v.voter
 ORDER BY v.voter
$$;
"""


def upgrade():
    bind = op.get_bind()
    actual = {c["name"]: c for c in sa.inspect(bind).get_columns(PROJECTION)}
    for name, kind in (("quorum_required", sa.SmallInteger()), ("quorum_approvers", JSONB())):
        if name not in actual:
            op.add_column(PROJECTION, sa.Column(name, kind, nullable=True))
            continue
        found = actual[name]
        if not isinstance(found["type"], type(kind)) or not found["nullable"]:
            raise RuntimeError(f"unexpected approval projection shape: {name}")

    api, kernel, owner = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),"
            "current_setting('app.execution_runtime_role'),current_user"
        )
    ).one()
    if not api or not kernel or api == kernel or owner in {api, kernel}:
        raise RuntimeError("distinct runtime roles required")
    quote = bind.dialect.identifier_preparer.quote
    bind.execute(sa.text(FUNCTION))
    bind.execute(sa.text(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC"))
    # Only the API decide path reads it; the kernel never decides approvals.
    bind.execute(sa.text(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {quote(api)}"))


def downgrade():
    op.execute(f"DROP FUNCTION IF EXISTS {SIGNATURE}")
    op.drop_column(PROJECTION, "quorum_approvers")
    op.drop_column(PROJECTION, "quorum_required")
