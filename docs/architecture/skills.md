# Skills

[简体中文](skills.zh-CN.md)

A Skill is an explicitly selected, owner-scoped Agent execution profile. It is
not an autonomous router and is never chosen by hidden recommendation logic.

## Contract

| Field                    | Meaning                                                                                                                          |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| `system_prompt`, `body`  | Instructions rendered into model context                                                                                         |
| `resources`              | Inline templates, scripts, and references mounted for the Run                                                                    |
| `allowed_tools`          | `null` adds no tool-name restriction; `[]` disables all tools; entries support exact names, `*` patterns, and the `a2a` group    |
| `mcp_server_refs`        | MCP servers that may contribute allowed tools                                                                                    |
| `a2a_server_refs`        | A2A servers that may contribute allowed tools                                                                                    |
| `recommended_model_id`   | Model selected only when the caller/session did not select one                                                                   |
| `agent_params`           | Admission freezes `temperature_override`; stored `max_iterations`/`max_retries` do not replace the Run's Execution Policy limits |
| `override_base_rules`    | Reserved field: stored, never consumed by the execution path (only evaluation reads it); Skill instructions are always appended  |
| `metadata`, `license`    | agentskills.io `SKILL.md` interop fields, kept for import/export; never read by execution                                        |
| `visibility`, owner/team | Resource authorization boundary                                                                                                  |

The UI or API optionally supplies `skill_id`; an Agent can run without a Skill.
Admission resolves the selected Skill in the current OwnerScope, verifies that
it is enabled, and freezes its identity and temperature override into Run input.
Recommended-model visibility and integration references are validated by Skill
CRUD; runtime consumers authorize the selected resources again.
There is no endpoint or feature flag for automatic Skill recommendation.

## Multiple bindings and progressive disclosure

A session binds up to 16 skills (`skill_bindings`, each `{skill_id, primary}`).
At most one binding is `primary`; `skill_id` stays its compatibility
projection, so old clients that only send `skill_id` keep working (it
re-points the primary and keeps the other bindings). Sending `skill_bindings`
replaces the whole set; both together must agree on the primary.

- The primary skill behaves as before: its full text is frozen at admission
  and inlined into the platform instructions.
- The other bound skills are listed by metadata only (name, description,
  allowed-tools summary, examples). Admission freezes that catalog into the Run
  input, and only for Agent v3/v4 prepared-context pins; other pins keep the
  primary alone. A bound skill already disabled or not visible at admission
  is not listed.
- The model loads a listed skill with the core, read-only, approval-free tool
  `skill_load(name)` (spec `skill.load`). The result is a short acknowledgement
  (name, `content_digest`, allowed tools): the full text enters later rounds
  once, as the protected source below. Instructions over 262144 characters (the
  primary's cap) are refused as a model-correctable tool error. The trusted catalog adapter adds kernel state
  (`skill_loaded`: skill id, digest, allowed tools as loaded). The v3 planner
  carries loaded skills into every later round's `context.prepare`,
  `model.call` and `tool.call` request.
- From the next round on, each loaded skill is a protected context source of
  kind `skill`. Its internal source id is `skill:<catalog position>:<skill id>:<digest>:<run id>`.
  The model sees only the Run-independent handle `skill:<n>`. Its
  `allowed_tools` intersect the catalog: loading only narrows. A loaded skill
  cannot add a tool the Run's grant, mode or exposure rules do not allow.
  Kernel tools (`plan_write`, `plan_update`, `context_read_source`,
  `tool_search`, `skill_load`) are never removed by a loaded skill. A
  restricted primary allow-list never hides `skill_load` (the binding
  mechanism); a delegated child gets it only through its delegation
  allow-list. Under `plan_required`, a gated round whose calls only prepare
  (`skill_load`, `context_read_source`, `tool_search`) is not a skipped plan:
  the next round stays gated, bounded by `max_iterations`.
- Changing the loaded skill (content digest) makes context preparation and
  source validation fail with `CONTEXT_RESOURCE_VERSION_CHANGED`. Disabling it
  or revoking access fails with `CONTEXT_RESOURCE_AUTHORIZATION_REVOKED`. These
  are the rules that already apply to the primary skill. The Run fails with
  that code and is not retried. A listed but unloaded skill that changes, is
  disabled or is deleted is simply no longer loadable in the Run (its frozen
  listing stays); it never fails this or a later turn. Later turns re-check
  only the primary and the skills earlier Runs actually loaded.
- Copied content produced while skills were loaded depends on them (revoked
  with them). A delegated child inherits the parent's bindings, re-frozen at
  its own admission. The legacy (non-context) model-call path stays
  single-skill.

## SKILL.md interop

`POST /api/skills/import` and `GET /api/skills/{id}/export` (`text/markdown`)
follow agentskills.io: frontmatter `name`, `description`, `allowed-tools` (a
list; omitted when unrestricted), `metadata` (the skill's own metadata plus
`category`, `icon` and `examples`) and an optional `license`; the body is the
skill `body`. Import is defensive. The document is capped at 512 KiB, the
frontmatter at 16 KiB and `metadata` at 8 KiB. YAML is read with a safe loader
that refuses anchors and aliases. Only JSON values are accepted, and timestamps
stay strings. Malformed YAML still degrades to a body-only import. Export writes
the frontmatter with `yaml.safe_dump`, checks that it parses back unchanged,
and appends the body verbatim (only the first frontmatter block is ever read).

## Tool narrowing

Tool availability is the intersection of platform registration, Run mode,
Operator scope, Skill allowlist, integration refs, and execution policy. A
Skill can narrow capability but cannot grant a tool that the caller or platform
does not already authorize.

Explicit MCP/A2A tool patterns require matching server refs. A selected Skill
with empty server refs contributes no servers; `allowed_tools=null` alone does
not waive this server selection. Global Skills may reference
only global integrations. Duplicate, missing, or foreign references are rejected at mutation; disabled
integrations are filtered from the runtime catalog. Tools without an explicit policy default to the most
conservative effect/idempotency/approval classification.

## Execution

On the legacy (non-context) path the model-call Activity reloads the selected Skill under the frozen OwnerScope,
appends its current instructions, and applies the frozen temperature setting.
The catalog likewise reloads its current tool restrictions. Disabling the Skill
after admission continues without that Skill's instructions/restrictions, with
a warning and model-call diagnostic flag; Skill content is not an immutable Run
snapshot. The Run's Execution Policy and owner/platform checks still apply. The Agent tool catalog mounts
Skill resources and exposes only admitted tools. External calls still use the
normal durable Activity and approval protocol; Skill text cannot bypass it.

Built-in Skills are seeded as product templates. User and team Skills are CRUD
resources with the same validation. Markdown import converts one document to a
native Skill before validation; runtime execution uses one native model only.
