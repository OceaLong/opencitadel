"""Cedar schema that every OpenCitadel policy set is validated against.

Encoding notes for policy authors:

* Principal is ``RunPrincipal::"agent:{run_id}"``; resource is
  ``Target::"{target_digest}"``. Optional attributes (``?``) are omitted when
  unknown, so policies must guard them with ``has`` -- reading an absent
  attribute is an evaluation error and the engine fails closed (deny).
* Cedar's validator rejects actions that are not declared in the schema, so a
  tool cannot be its own action id. Every tool call is evaluated as
  ``Tool::Action::"__any__"`` and the tool identity and its metadata are
  exposed as ``context.tool.*`` (``context.tool.name == "web_search"``).
  Remediations are a closed set and are declared individually
  (``Remediation::Action::"restart" | "scale" | "rollback"``), all members of
  the group ``Remediation::Action::"__any__"``.
* ``context.tool.effect`` (and the other tool attributes) are plain ``String``
  values rather than an enum so new ``ToolEffect`` values (``kernel_state``,
  ``irreversible``, ...) need no schema change; unknown values simply match no
  policy.
* ``context.stage`` is one of ``invoke``, ``auto``, ``single_approval``,
  ``self_approval``. Each request is evaluated once per stage and the four
  Allow/Deny answers map to a risk tier (see ``model.decide``):
  invoke denied -> deny (T3); auto allowed -> T0; single_approval allowed ->
  T1; otherwise T2. ``self_approval`` independently sets whether the requester
  may approve their own call.
* ``context.suspicion_score`` is a Cedar ``decimal`` (4 fractional digits);
  compare with ``.lessThan(decimal("0.5"))`` and friends. It is absent when
  the round's context had no finding. Heuristic scores are coarse (0.25 per
  fixed signal; ordinary text such as "you are now logged in" scores 0.25):
  do not raise a tier or deny on a score below 0.5.
* Policy-visible tool arguments reach Cedar only through ``context.args_view``,
  a closed record with a fixed set of optional, typed slots (``amount: Long``,
  ``currency``, ``recipient_domain``, ``namespace``, ``target_host``,
  ``path_prefix``: ``String``). Cedar records are closed and this cedarpy
  build rejects open records (``additionalAttributes``), so arbitrary per-tool
  keys cannot be exposed. An ``x-policy-visible`` argument fills the slot with
  the same name; names without a slot are not sent to Cedar, and a value of the
  wrong type (a string or float ``amount``, a bool where a String is expected,
  ...) is omitted, never coerced. Guard every read with ``has``:
  ``context.args_view has amount && context.args_view.amount > 1000``. The full
  argument map still enters ``PolicyRequest.input_digest``.
"""

CEDAR_SCHEMA_TEXT = """
entity RunPrincipal {
  requester_user_id: String,
  team_id?: String,
  scope_type: String,
  purpose: String,
  depth: Long,
};

entity Target {
  kind: String,
  host?: String,
  path_prefix?: String,
  kb_version_id?: String,
  integration_id?: String,
};

type ToolAttributes = {
  name: String,
  family: String,
  effect: String,
  capability: String,
  idempotency: String,
  approval: String,
  approval_kind: String,
  exposure_tier: String,
  integration_kind: String,
};

type ArgsView = {
  amount?: Long,
  currency?: String,
  recipient_domain?: String,
  namespace?: String,
  target_host?: String,
  path_prefix?: String,
};

type PolicyContext = {
  stage: String,
  tool: ToolAttributes,
  args_view: ArgsView,
  is_child_run: Bool,
  batch_size: Long,
  remaining_budget?: Long,
  suspicion_score?: decimal,
};

namespace Tool {
  action "__any__" appliesTo {
    principal: RunPrincipal,
    resource: Target,
    context: PolicyContext,
  };
}

namespace Remediation {
  action "__any__";
  action "restart", "scale", "rollback" in ["__any__"] appliesTo {
    principal: RunPrincipal,
    resource: Target,
    context: PolicyContext,
  };
}
"""

__all__ = ["CEDAR_SCHEMA_TEXT"]
