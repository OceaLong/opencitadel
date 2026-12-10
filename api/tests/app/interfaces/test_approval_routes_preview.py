"""P4-04 approval card: GET /approvals exposes the frozen tool preview."""

from tests.app.interfaces.test_approval_routes_card_fields import _client, _entry


async def test_ready_preview_reaches_the_card():
    entry = _entry(preview_status="ready", preview_summary="write_file /a.py: +1 -1 lines")
    with _client([entry]) as client:
        (item,) = client.get("/approvals").json()["data"]["items"]
    assert item["preview_status"] == "ready"
    assert item["preview_summary"] == "write_file /a.py: +1 -1 lines"


async def test_unavailable_preview_is_shown_and_the_approval_stays_listed():
    entry = _entry(preview_status="preview_unavailable")
    with _client([entry]) as client:
        (item,) = client.get("/approvals?status=pending").json()["data"]["items"]
    assert (item["preview_status"], item["preview_summary"]) == ("preview_unavailable", None)
    assert item["status"] == "pending"


async def test_unknown_stored_status_reads_as_none():
    with _client([_entry(preview_status="garbage")]) as client:
        (item,) = client.get("/approvals").json()["data"]["items"]
    assert item["preview_status"] == "none"


async def test_remediation_plan_card_reaches_the_inbox():
    from app.application.services.patrol_remediation_service import plan_card
    from tests.app.patrol_actuator_support import plan_envelope

    plan = plan_envelope()
    card = plan_card({"status": "ready", **plan})
    entry = _entry(preview_status="ready", preview_summary=card["summary"])
    with _client([entry]) as client:
        (item,) = client.get("/approvals").json()["data"]["items"]
    assert item["preview_status"] == "ready"
    assert plan["plan_digest"][:12] in item["preview_summary"]
    assert "deployment/api in opencitadel" in item["preview_summary"]


async def test_re_approval_after_a_changed_preview_is_labelled_on_the_card():
    """Decision ⑪: a ``changed`` row is a ready preview flagged ``preview_changed``."""
    entry = _entry(preview_status="changed", preview_summary="write_file /a.py: +2 -1 lines")
    with _client([entry, _entry(preview_status="ready")]) as client:
        changed, plain = client.get("/approvals").json()["data"]["items"]
    assert (changed["preview_status"], changed["preview_changed"]) == ("ready", True)
    assert changed["preview_summary"] == "write_file /a.py: +2 -1 lines"
    assert plain["preview_changed"] is False


def test_re_approval_decision_audit_records_the_preview_change():
    from app.application.services.agent_service import _decision_audit
    from app.application.services.approver_eligibility import QuorumVote

    changed = _decision_audit(_entry(preview_status="changed"), "approved", "", QuorumVote())
    assert changed["preview_changed"] is True
    plain = _decision_audit(_entry(preview_status="ready"), "approved", "", QuorumVote())
    assert "preview_changed" not in plain
