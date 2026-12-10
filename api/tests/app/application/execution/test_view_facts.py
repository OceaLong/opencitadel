from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.application.execution.view_facts import attempt_key, to_view_fact
from app.domain.execution.events import StoredEvent


def event(kind, payload, version=1):
    return StoredEvent(
        position=7,
        event_id=UUID(int=7),
        stream_type="run",
        stream_id=str(UUID(int=1)),
        stream_version=1,
        event_type=kind,
        event_schema_version=version,
        public_payload=payload,
        internal_payload={"private": "hidden"},
        secret_ref=None,
        owner_user_id="u",
        team_id=None,
        correlation_id=UUID(int=1),
        causation_id=None,
        occurred_at=datetime(2026, 9, 7, tzinfo=UTC),
        prev_hash="0" * 64,
        event_hash="1" * 64,
    )


def test_reclaim_cannot_collapse_attempts():
    assert attempt_key("a", 1, 1) != attempt_key("a", 1, 2)
    assert attempt_key("a", 1, 2) == attempt_key("a", 1, 2)


def test_context_diagnostics_are_allowlisted_and_never_assistant_messages():
    from app.application.execution.view_facts import to_view_facts

    payload = {
        "activity_id": str(UUID(int=2)),
        "generation": 0,
        "claim_generation": 1,
        "public_data": {
            "kind": "context",
            "context": {
                "stage": "compact",
                "state": "compacted",
                "context_digest": "a" * 64,
                "original_sources": 123,
            },
        },
    }
    facts = to_view_facts(event("ActivityCompleted", payload))
    assert len(facts) == 1
    assert facts[0].kind == "step"
    diagnostic = facts[0].playback_patch()["patch"]["context"]
    assert diagnostic["original_sources"] == 123
    assert diagnostic["context_digest"] == "a" * 64
    payload["public_data"]["context"]["private_source_text"] = "must stay private"
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        to_view_facts(event("ActivityCompleted", payload))[0].playback_patch()


@pytest.mark.parametrize("stage", ["prepare", "compact"])
def test_pending_context_activity_exposes_its_stage_without_private_payload(stage):
    from app.application.execution.view_facts import sanitize_patch

    fact = to_view_fact(
        event(
            "ActivityRequested",
            {"activity_id": str(UUID(int=2)), "activity_type": f"context.{stage}"},
        )
    )
    assert fact.patch["context"] == {"stage": stage}
    assert fact.patch["status"] == "queued"
    assert "private" not in str(fact.playback_patch())
    sanitized = fact.playback_patch()["patch"]
    assert sanitize_patch("step", sanitized) == sanitized


def test_no_send_contract_drift_is_explicit_public_evidence():
    drift = {"reason": "contract_changed", "subject_digest": "a" * 64, "tool_name": "scale"}
    fact = to_view_fact(
        event(
            "ActivityFailed",
            {
                "activity_id": str(UUID(int=2)),
                "generation": 0,
                "claim_generation": 1,
                "failure_code": "TOOL_CONTRACT_CHANGED",
                "public_data": {"status": "not_sent", "contract_drift": drift},
            },
        )
    )
    assert fact.playback_patch()["patch"]["contract_drift"] == drift


def test_approval_preview_preserves_subject_identity_and_redacts_serialized_secret_values():
    fact = to_view_fact(
        event(
            "ApprovalRequested",
            {
                "approval_id": str(UUID(int=3)),
                "subject_activity_id": str(UUID(int=2)),
                "subject_digest": "b" * 64,
                "public_preview": {
                    "arguments_json": '{"namespace":"prod","password":"private-value"}',
                    "redacted": False,
                },
            },
        )
    )
    patch = fact.playback_patch()["patch"]
    assert patch["subject_digest"] == "b" * 64
    assert patch["public_preview"]["redacted"] is True
    assert "private-value" not in patch["public_preview"]["arguments_json"]
    assert "prod" in patch["public_preview"]["arguments_json"]


def test_same_named_calls_have_distinct_steps_and_no_private_payload():
    a = to_view_fact(
        event(
            "ActivityRequested",
            {
                "activity_id": str(UUID(int=2)),
                "generation": 0,
                "activity_type": "tool",
                "public_data": {"tool_name": "search", "unexpected": "private"},
            },
        )
    )
    b = to_view_fact(
        event(
            "ActivityRequested",
            {
                "activity_id": str(UUID(int=3)),
                "generation": 0,
                "activity_type": "tool",
                "public_data": {"tool_name": "search"},
            },
        )
    )
    assert a.entity_id != b.entity_id
    assert a.patch["started_at"] is None
    assert a.patch["parent_step_id"] is None
    assert "private" not in str(a)


def test_legacy_completion_does_not_invent_start_or_attempt():
    fact = to_view_fact(
        event(
            "ActivityCompleted",
            {"activity_id": str(UUID(int=2)), "generation": 0, "public_data": {"success": False}},
        )
    )
    assert fact.patch["attempt_id"] is None
    assert "started_at" not in fact.patch
    assert fact.patch["status"] == "completed"
    assert fact.patch["business_outcome"] == "failure"


def test_fact_bundle_keeps_message_and_step_and_scrubs_text():
    from app.application.execution.view_facts import to_view_facts

    facts = to_view_facts(
        event(
            "ActivityCompleted",
            {
                "activity_id": str(UUID(int=2)),
                "generation": 0,
                "claim_generation": 2,
                "public_data": {
                    "kind": "message",
                    "message": "password=hidden object://private/ref",
                    "role": "assistant",
                },
            },
            2,
        )
    )
    assert [f.kind for f in facts] == ["step", "message"]
    assert "hidden" not in str(facts)
    assert "object://" not in str(facts)


def test_unknown_generation_is_not_zero_and_wait_reason_uses_formal_field():
    fact = to_view_fact(
        event("ActivityRequested", {"activity_id": str(UUID(int=2)), "activity_type": "tool"})
    )
    assert ":0:" not in fact.entity_id
    assert (
        to_view_fact(event("RunWaiting", {"reason": "approval"})).patch["wait_reason"] == "approval"
    )


def test_run_retry_events_are_visible_facts():
    assert (
        to_view_fact(event("RunAttemptFailed", {"failure_code": "failed"})).patch["status"]
        == "waiting"
    )
    assert to_view_fact(event("RunRetried", {})).patch["status"] == "queued"


@pytest.mark.parametrize("mode", ["recorded", "isolated"])
def test_evaluation_mode_comes_from_formal_admission_source(mode):
    fact = to_view_fact(
        event(
            "RunCreated",
            {
                "family": "agent",
                "source_entity_type": f"evaluation_{mode}_case",
                "source_entity_id": "fixed-result:0",
            },
        )
    )
    assert fact.patch["execution_mode"] == mode
    assert fact.playback_patch()["patch"]["execution_mode"] == mode
    assert "execution_mode" not in to_view_fact(event("RunCompleted", {})).patch


@pytest.mark.parametrize("source_type", ["session", "evaluation_judge", "recorded"])
def test_other_admission_sources_do_not_invent_evaluation_mode(source_type):
    fact = to_view_fact(
        event(
            "RunCreated",
            {"family": "agent", "source_entity_type": source_type, "source_entity_id": "source"},
        )
    )
    assert "execution_mode" not in fact.patch
    assert "execution_mode" not in fact.playback_patch()["patch"]


def test_journal_fact_rejects_unapproved_nested_payloads():
    import pytest

    from app.application.execution.view_facts import ProjectionFact

    with pytest.raises(ValueError, match="unapproved"):
        ProjectionFact(
            1, 0, None, "step", "s", {"input_payload": {"nested": "hidden"}}, "formal"
        ).playback_patch()
    with pytest.raises(ValueError, match="Extra inputs"):
        ProjectionFact(
            1,
            0,
            None,
            "run",
            "r",
            {"source": {"entity_id": "x", "entity_type": "session", "private": "hidden"}},
            "formal",
        ).playback_patch()


def test_terminal_step_fact_matches_frozen_public_dto():
    from app.application.dto.execution_view import StepView

    fact = to_view_fact(
        event(
            "ActivityCompleted",
            {
                "activity_id": str(UUID(int=2)),
                "generation": 0,
                "claim_generation": 2,
                "public_data": {"kind": "tool", "status": "failed"},
            },
        )
    )
    row = StepView.model_validate(
        {
            "step_id": fact.entity_id,
            "run_id": UUID(int=1),
            "kind": "tool",
            "projection_revision": 1,
            "completeness": {"state": "partial", "missing_fields": [], "missing_intervals": []},
            **fact.patch,
        }
    )
    assert row.status == "completed"
    assert row.business_outcome == "failure"


def test_p3_approval_batch_events_project_one_approval_fact_per_item():
    from app.application.execution.view_facts import to_view_facts

    first, second = str(UUID(int=21)), str(UUID(int=22))
    requested = to_view_facts(
        event(
            "ApprovalBatchRequested",
            {
                "batch_id": str(UUID(int=20)),
                "subjects": [
                    {
                        "approval_id": approval_id,
                        "subject_activity_id": str(UUID(int=30 + index)),
                        "subject_digest": f"{index:064x}",
                        "subject_label": "write_file",
                        "risk_summary": "writes a file",
                        "approval_kind": "tool_effect",
                        "public_preview": {},
                    }
                    for index, approval_id in enumerate((first, second))
                ],
                "batch_digest": "b" * 64,
                "expires_at": "2026-09-07T01:00:00+00:00",
            },
        )
    )
    assert [(fact.kind, fact.entity_id, fact.patch["status"]) for fact in requested] == [
        ("approval", first, "waiting"),
        ("approval", second, "waiting"),
    ]
    patch = requested[1].playback_patch()["patch"]
    assert patch["subject_digest"] == f"{1:064x}"
    assert patch["subject_activity_id"] == str(UUID(int=31))
    assert patch["public_preview"] is None
    assert patch["batch_id"] == str(UUID(int=20))

    decided = to_view_fact(
        event(
            "ApprovalDecided",
            {
                "approval_id": first,
                "decision": "declined_with_feedback",
                "actor_user_id": "reviewer",
                "feedback": "not this one",
                "expected_subject_digest": f"{0:064x}",
                "batch_id": str(UUID(int=20)),
            },
        )
    )
    assert decided.patch["batch_id"] == str(UUID(int=20))
    assert decided.patch["decision"] == "declined_with_feedback"
    assert "feedback" not in decided.patch

    expired = to_view_facts(
        event(
            "ApprovalBatchExpired",
            {"batch_id": str(UUID(int=20)), "approval_ids": [first, second]},
        )
    )
    assert [(fact.entity_id, fact.playback_patch()["patch"]) for fact in expired] == [
        (first, {"approval_id": first, "batch_id": str(UUID(int=20)), "status": "expired"}),
        (second, {"approval_id": second, "batch_id": str(UUID(int=20)), "status": "expired"}),
    ]
    assert to_view_fact(event("ApprovalBatchExpired", {"approval_ids": [first]})) is None


def test_deferred_approval_timer_is_a_notice_without_a_view_fact():
    """P3 final review I3: the approval keeps its waiting status."""
    from app.application.execution.view_facts import to_view_facts

    deferred = event(
        "ApprovalTimerDeferred",
        {
            "approval_id": str(UUID(int=9)),
            "batch_id": None,
            "command_type": "ExpireApproval",
            "due_at": "2026-09-07T00:15:00Z",
        },
    )
    assert to_view_fact(deferred) is None
    assert to_view_facts(deferred) == ()
