"""Single source for every production activity-type identifier (D10).

Activity types are the string contract between decision planners and the
activity registry. Handlers and planners must reference these constants —
string literals may only appear here and in tests, guarded by contract tests.
"""

from __future__ import annotations

RETRIEVAL_SEARCH = "retrieval.search"
MODEL_CALL = "model.call"
CONTEXT_PREPARE = "context.prepare"
CONTEXT_COMPACT = "context.compact"
TOOL_CALL = "tool.call"
TOOL_INTENT_REFRESH = "tool.intent_refresh"
# Phase 4: read-only dry run of an approval-gated call (before RequestApproval).
TOOL_PREVIEW = "tool.preview"
# Phase 4 (P4-07): read-only external injection classification of a prepared
# context; contextual like context.prepare (declared by definitions that run it).
SAFETY_CLASSIFY = "safety.classify"
KNOWLEDGE_BUILD = "knowledge.build"
CHILD_RUN_START = "child_run.start"
PATROL_EXECUTE = "patrol.execute"
PATROL_VALIDATE = "patrol.validate"
REMEDIATION_EXECUTE = "remediation.execute"

ALL_ACTIVITY_TYPES: frozenset[str] = frozenset(
    {
        RETRIEVAL_SEARCH,
        MODEL_CALL,
        TOOL_CALL,
        TOOL_INTENT_REFRESH,
        TOOL_PREVIEW,
        KNOWLEDGE_BUILD,
        CHILD_RUN_START,
        PATROL_EXECUTE,
        PATROL_VALIDATE,
        REMEDIATION_EXECUTE,
    }
)

__all__ = [
    "ALL_ACTIVITY_TYPES",
    "CHILD_RUN_START",
    "KNOWLEDGE_BUILD",
    "MODEL_CALL",
    "PATROL_EXECUTE",
    "PATROL_VALIDATE",
    "REMEDIATION_EXECUTE",
    "RETRIEVAL_SEARCH",
    "SAFETY_CLASSIFY",
    "TOOL_CALL",
    "TOOL_INTENT_REFRESH",
    "TOOL_PREVIEW",
]
