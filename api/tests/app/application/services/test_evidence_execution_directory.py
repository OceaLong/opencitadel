"""P4-08: the evidence package ``execution/`` directory and ``include_content``."""

import hashlib
import io
import json
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.application.services.evidence_service import EvidenceService
from app.application.services.execution_evidence_collector import (
    _TEXT_LIMIT,
    MAX_EVENTS_PER_RUN,
    EvidenceContentRef,
    EvidenceRunRecords,
    _redact_strings,
    _short,
)
from app.domain.execution.effect import (
    EffectEvidenceRef,
    EffectObservation,
    EffectOperationSpec,
    EffectState,
)
from app.domain.execution.run import RunState
from app.domain.models.scope import OwnerScope
from app.domain.models.session import Session, SessionStatus
from tests.app.application.services.test_evidence_service import (
    _Artifacts,
    _AuditService,
    _Governance,
    _profile,
    _Uow,
)
from tests.app.application_test_support import (
    EmptyEvidenceSessionQuery,
    FakeReportRenderer,
    FixedEvidenceSigner,
)

RUN = "11111111-1111-4111-8111-111111111111"
TOOL_ACTIVITY = "22222222-2222-4222-8222-222222222222"
MODEL_ACTIVITY = "33333333-3333-4333-8333-333333333333"
INVOCATION = "44444444-4444-4444-8444-444444444444"
APPROVAL = "55555555-5555-4555-8555-555555555555"
OPERATION = "66666666-6666-4666-8666-666666666666"
D = {name: hashlib.sha256(name.encode()).hexdigest() for name in "abcdefghijk"}

# Credential-shaped strings an export must never carry (built at runtime so the
# source file itself holds no secret-shaped literal).
AWS_KEY = "AKIA" + "Z" * 16
GITHUB_TOKEN = "ghp_" + "a1B2" * 9
BEARER = "Bearer " + "eyJhbGciOiJI" + "." + "x" * 12 + "." + "y" * 12
DB_PASSWORD = "hunter2" + "Xyz9"
CREDENTIALS = (AWS_KEY, GITHUB_TOKEN, "x" * 12 + "." + "y" * 12, DB_PASSWORD)


def _state() -> dict:
    observed = datetime(2026, 8, 24, 0, 0, 40, tzinfo=UTC)
    effect = EffectState(
        spec=EffectOperationSpec(
            operation_id=UUID(OPERATION),
            invocation_id=UUID(INVOCATION),
            run_id=UUID(RUN),
            activity_id=UUID(TOOL_ACTIVITY),
            generation=0,
            provider_identity="mcp:ops/restart",
            provider_locator={"server_id": "ops"},
            contract_digest=D["a"],
            arguments_digest=D["b"],
            target_digest=D["c"],
            idempotency_key="key-1",
            capability="dedupe_resolve",
        ),
        state="applied",
        latest_receipt=EffectObservation(
            receipt_id=UUID(OPERATION),
            state="applied",
            source="provider_receipt",
            evidence=EffectEvidenceRef(ref="execution/results/private-object", sha256=D["d"]),
            observed_at=observed,
            result_ref="execution/results/private-result",
            result_digest=D["e"],
            reason="provider said password=" + DB_PASSWORD,
        ),
        result_ref="execution/results/private-result",
    )
    return RunState(
        run_id=UUID(RUN),
        effect_operations=(effect,),
        policy_evaluations=((UUID(INVOCATION), "T1", D["f"]),),
        previews=((UUID(INVOCATION), D["g"]),),
        approval_subjects=((UUID(APPROVAL), UUID(TOOL_ACTIVITY), D["h"]),),
        activity_results=((UUID(TOOL_ACTIVITY), 0, "execution/results/x", "summary", D["i"]),),
    ).model_dump(mode="json")


def _content_body(secret: bool = True) -> str:
    value = {
        "kind": "tool",
        "arguments": {"command": "deploy", "api_key": "plain-key-value"},
        "content": (
            f"export DB_PASSWORD={DB_PASSWORD}\nkey {AWS_KEY} and {GITHUB_TOKEN}\n"
            f"Authorization: {BEARER}"
            if secret
            else "all good"
        ),
        # A serialized result whose secret follows a JSON opening quote.
        "raw": json.dumps({"cmd": f"password={DB_PASSWORD}"}),
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class _Source:
    def __init__(self, *, content_bodies: dict[str, str], events: int = 3) -> None:
        self.content_bodies = content_bodies
        self.event_count = events
        self.calls: list[tuple] = []

    async def run_records(self, *, run_id, owner_scope):
        self.calls.append(("run_records", run_id, owner_scope))
        refs = tuple(
            EvidenceContentRef(
                content_id=f"00000000-0000-4000-8000-00000000000{index}",
                run_id=RUN,
                activity_id=activity,
                phase=phase,
                content_digest=digest,
                byte_length=len(self.content_bodies[digest].encode()),
                redacted=False,
            )
            for index, (activity, phase, digest) in enumerate(
                [
                    (TOOL_ACTIVITY, "input", D["j"]),
                    (MODEL_ACTIVITY, "output", D["k"]),
                ]
            )
            if digest in self.content_bodies
        )
        return EvidenceRunRecords(
            state=_state(),
            activities=(
                {
                    "activity_id": TOOL_ACTIVITY,
                    "activity_type": "tool.call",
                    "invocation_id": INVOCATION,
                    "status": "succeeded",
                    "attempt": 1,
                    "failure_code": None,
                },
                {
                    "activity_id": MODEL_ACTIVITY,
                    "activity_type": "model.call",
                    "invocation_id": None,
                    "status": "succeeded",
                    "attempt": 1,
                    "failure_code": None,
                },
            ),
            approvals=(
                {
                    "approval_id": APPROVAL,
                    "invocation_id": INVOCATION,
                    "subject_activity_id": TOOL_ACTIVITY,
                    "approval_kind": "tool_effect",
                    "status": "decided",
                    "decision": "approved",
                    "decided_by_user_id": "user-2",
                    "feedback": f"ok token={DB_PASSWORD}",
                    "requested_at": "2026-08-24T00:00:10+00:00",
                    "decided_at": "2026-08-24T00:00:20+00:00",
                    "tier": "T1",
                    "self_approval_permitted": False,
                    "quorum_required": None,
                    "quorum_approvers": None,
                    "matched_policy_ids": ["baseline.t1"],
                    "preview_status": "ready",
                },
            ),
            usage=(
                {
                    "activity_id": MODEL_ACTIVITY,
                    "call_identity": "call-1",
                    "purpose": "agent",
                    "model_revision": "model-r1",
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "cache_read_tokens": None,
                    "cache_write_tokens": None,
                    "price_revision": "p1",
                    "cost_usd": "0.0012",
                    "replayed": False,
                    "queue_wait_ms": 1,
                    "ttft_ms": 2,
                    "stream_ms": 3,
                    "total_ms": 6,
                    "occurred_at": "2026-08-24T00:00:30+00:00",
                },
            ),
            content_refs=refs,
        )

    async def public_events(self, *, run_id, owner_scope, limit):
        self.calls.append(("public_events", run_id, owner_scope, limit))
        events = [
            {
                "position": index + 1,
                "event_id": f"00000000-0000-4000-9000-{index:012d}",
                "event_type": "tool",
                "stream_version": index + 1,
                "occurred_at": "2026-08-24T00:00:30+00:00",
                "payload": {
                    "status": "completed",
                    "name": "shell_execute",
                    "tool_call_id": "call-1",
                    "args": {"command": f"echo {AWS_KEY}"},
                    "content": f"Authorization: {BEARER}",
                    "reason": f"failed with {GITHUB_TOKEN}",
                    "payload": {"note": "free text", "tool_name": "shell_execute"},
                },
            }
            for index in range(self.event_count)
        ]
        return tuple(events[:limit])

    async def content_body(self, *, ref, owner_scope):
        self.calls.append(("content_body", ref.content_digest))
        return self.content_bodies.get(ref.content_digest)


def _service(source, *, max_content_bytes: int = 1_048_576) -> EvidenceService:
    session = Session(
        id="session-1",
        title="demo",
        owner_user_id="user-1",
        status=SessionStatus.COMPLETED,
        created_at=datetime(2026, 8, 24, tzinfo=UTC),
        updated_at=datetime(2026, 8, 24, 0, 1, tzinfo=UTC),
    )
    profile = _profile()
    profile["runs"][0]["run_id"] = RUN
    return EvidenceService(
        lambda: _Uow(session),
        _AuditService(),
        _Artifacts(),
        _Governance(profile),
        FakeReportRenderer(None),
        FixedEvidenceSigner(),
        EmptyEvidenceSessionQuery(),
        execution_source=source,
        max_content_bytes=max_content_bytes,
    )


def _files(package: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.asyncio
async def test_package_contains_execution_refs_and_digests_without_content_by_default():
    source = _Source(content_bodies={D["j"]: _content_body(), D["k"]: _content_body(False)})
    scope = OwnerScope.personal("user-1")

    files = _files(await _service(source).build_session_evidence_package("session-1", scope))

    assert f"execution/runs/{RUN}/events.json" in files
    assert f"execution/invocations/{INVOCATION}.json" in files
    assert f"execution/model_calls/{MODEL_ACTIVITY}.json" in files
    assert not [name for name in files if name.startswith("execution/content/")]
    assert not [call for call in source.calls if call[0] == "content_body"]
    # Every source read is bound to the session's owner scope.
    assert {call[2] for call in source.calls} == {scope}

    invocation = json.loads(files[f"execution/invocations/{INVOCATION}.json"])
    effect = invocation["effects"][0]
    assert (effect["contract_digest"], effect["arguments_digest"]) == (D["a"], D["b"])
    assert effect["result_digest"] == D["e"]
    assert invocation["policy_evaluations"] == [{"tier": "T1", "policy_revision_digest": D["f"]}]
    assert invocation["preview_digests"] == [D["g"]]
    approval = invocation["approvals"][0]
    assert approval["decision"] == "approved"
    assert approval["subject_digest"] == D["h"]
    assert approval["matched_policy_ids"] == ["baseline.t1"]
    assert invocation["content_refs"] == [
        {
            "activity_id": TOOL_ACTIVITY,
            "phase": "input",
            "content_digest": D["j"],
            "byte_length": len(_content_body().encode()),
            "redacted": False,
        }
    ]
    serialized = files[f"execution/invocations/{INVOCATION}.json"].decode()
    # Private storage references and free text never leave the kernel.
    assert "execution/results" not in serialized
    assert "feedback" not in serialized
    assert "provider_locator" not in serialized

    model_call = json.loads(files[f"execution/model_calls/{MODEL_ACTIVITY}.json"])
    assert model_call["usage"][0]["input_tokens"] == 120
    assert model_call["payload_digests"] == [
        {
            "phase": "output",
            "content_digest": D["k"],
            "byte_length": len(_content_body(False).encode()),
            "redacted": False,
        }
    ]

    events = json.loads(files[f"execution/runs/{RUN}/events.json"])
    assert events["truncated"] is False
    first = events["events"][0]
    assert first["payload"]["name"] == "shell_execute"
    assert first["payload"]["payload"] == {"tool_name": "shell_execute"}
    assert "args" not in first["payload"]
    assert "content" not in first["payload"]
    assert set(first["omitted_fields"]) == {"args", "content", "payload.note"}

    manifest = json.loads(files["manifest.json"])
    hashes = manifest["file_hashes"]
    for name, data in files.items():
        # Signatures over manifest.json cannot be hashed into it.
        if name not in {"manifest.json", "chain-signature.txt", "signatures.json"}:
            assert hashes[name] == hashlib.sha256(data).hexdigest()
    assert list(hashes) == sorted(hashes)
    execution = manifest["execution"]
    assert execution["include_content"] is False
    assert execution["content_truncated"] is False
    assert execution["runs"] == [{"run_id": RUN, "event_count": 3, "events_truncated": False}]
    assert manifest["anchor"] == {"requested": False, "status": "not_requested"}
    for data in files.values():
        for secret in CREDENTIALS:
            assert secret.encode() not in data


@pytest.mark.asyncio
async def test_execution_directory_is_deterministic_and_events_are_capped():
    source = _Source(content_bodies={}, events=MAX_EVENTS_PER_RUN + 5)
    scope = OwnerScope.personal("user-1")
    service = _service(source)

    first = _files(await service.build_session_evidence_package("session-1", scope))
    second = _files(await service.build_session_evidence_package("session-1", scope))

    execution_files = sorted(name for name in first if name.startswith("execution/"))
    assert execution_files == sorted(name for name in second if name.startswith("execution/"))
    for name in execution_files:
        assert first[name] == second[name]
    events = json.loads(first[f"execution/runs/{RUN}/events.json"])
    assert len(events["events"]) == MAX_EVENTS_PER_RUN
    assert events["truncated"] is True
    assert ("public_events", RUN, scope, MAX_EVENTS_PER_RUN + 1) in source.calls
    manifest = json.loads(first["manifest.json"])
    assert manifest["execution"]["runs"][0]["events_truncated"] is True


@pytest.mark.asyncio
async def test_include_content_adds_sanitized_bodies_bounded_by_max_bytes():
    small = _content_body(False)
    large = _content_body() + " " * 0
    source = _Source(content_bodies={D["j"]: large, D["k"]: small})
    scope = OwnerScope.personal("user-1")

    unbounded = _files(
        await _service(source).build_session_evidence_package(
            "session-1", scope, include_content=True, anchor=True
        )
    )
    content_files = sorted(name for name in unbounded if name.startswith("execution/content/"))
    assert content_files == [f"execution/content/{D['j']}.json", f"execution/content/{D['k']}.json"]
    tool_input = json.loads(unbounded[f"execution/content/{D['j']}.json"])
    assert tool_input["content_digest"] == D["j"]
    assert tool_input["phase"] == "input"
    assert tool_input["body"]["arguments"] == {"command": "deploy", "api_key": "[redacted]"}
    manifest = json.loads(unbounded["manifest.json"])
    assert manifest["execution"]["include_content"] is True
    assert manifest["execution"]["content_truncated"] is False
    assert manifest["anchor"] == {
        "requested": True,
        "status": "anchor_unavailable",
        "kind": "none",
    }
    budget = len(unbounded[f"execution/content/{D['j']}.json"])

    # A budget that fits only the first (tool input) body: the model output is
    # referenced only, and the manifest says the content was truncated.
    bounded = _files(
        await _service(source, max_content_bytes=budget + 10).build_session_evidence_package(
            "session-1", scope, include_content=True
        )
    )
    assert f"execution/content/{D['j']}.json" in bounded
    assert f"execution/content/{D['k']}.json" not in bounded
    included = sum(len(data) for name, data in bounded.items() if "execution/content/" in name)
    assert included <= budget + 10
    execution = json.loads(bounded["manifest.json"])["execution"]
    assert execution["content_truncated"] is True
    assert execution["content_bytes"] == included
    assert execution["content_max_bytes"] == budget + 10
    assert execution["content_omitted"] == [{"content_digest": D["k"], "reason": "max_bytes"}]
    # The reference still names the omitted body.
    model_call = json.loads(bounded[f"execution/model_calls/{MODEL_ACTIVITY}.json"])
    assert model_call["payload_digests"][0]["content_digest"] == D["k"]


@pytest.mark.asyncio
async def test_content_never_contains_credential_pattern():
    source = _Source(content_bodies={D["j"]: _content_body(), D["k"]: _content_body()})

    files = _files(
        await _service(source).build_session_evidence_package(
            "session-1", OwnerScope.personal("user-1"), include_content=True
        )
    )

    assert [name for name in files if name.startswith("execution/content/")]
    for name, data in files.items():
        for secret in CREDENTIALS:
            assert secret.encode() not in data, (name, secret)
    body = json.loads(files[f"execution/content/{D['j']}.json"])["body"]
    assert "deploy" in json.dumps(body)

    # Review probes: secrets hidden in YAML, URLs, dict keys, prefixed/escaped/
    # double-encoded JSON and env lines, each exported as its own content body.
    pw = DB_PASSWORD
    probes = [
        json.dumps({"stdout": 'result: {"cmd":"password=' + pw + '"}'}),
        json.dumps({"stdout": 'config {"password": "' + pw + '"}'}),
        json.dumps({"stdout": "db:\n  password: " + pw}),
        json.dumps({"env": {"DB_PASSWORD=" + pw: 1}}),
        json.dumps({"client_secret": pw, "Authorization": "Basic " + "dXNlcjpwYXNz"}),
        json.dumps({"stdout": "postgres://u:" + pw + "@db/x"}),
        json.dumps({"stdout": json.dumps(json.dumps({"password": pw}))}),
        json.dumps("password=" + pw),
        "password=" + pw,
        json.dumps({"stdout": '"password=' + pw + '"'}),
        json.dumps({"stdout": 'log line {\\"password\\": \\"' + pw + '\\"}'}),
        json.dumps({"stdout": 'resp {"apiKey": "' + pw + '"}'}),
        json.dumps({"stdout": "[1, 2] then password: " + pw}),
        json.dumps({"stdout": '{"password": "' + pw + '", '}),
        json.dumps({"stdout": "MYSQL_ROOT_PASSWORD=" + pw}),
    ]
    for probe in probes:
        digest = hashlib.sha256(probe.encode()).hexdigest()
        probe_source = _Source(content_bodies={D["j"]: probe})
        original = probe_source.run_records

        async def _records(*, run_id, owner_scope, _original=original, _digest=digest):
            records = await _original(run_id=run_id, owner_scope=owner_scope)
            return replace(
                records,
                content_refs=tuple(
                    replace(ref, content_digest=_digest) for ref in records.content_refs
                ),
            )

        probe_source.run_records = _records
        probe_source.content_bodies = {D["j"]: probe, digest: probe}
        exported = _files(
            await _service(probe_source).build_session_evidence_package(
                "session-1", OwnerScope.personal("user-1"), include_content=True
            )
        )
        assert f"execution/content/{digest}.json" in exported, probe
        for name, data in exported.items():
            assert pw.encode() not in data, (probe, name)


@pytest.mark.asyncio
async def test_unavailable_content_is_referenced_not_exported():
    source = _Source(content_bodies={D["j"]: _content_body(False)})

    async def _unavailable(*, ref, owner_scope):
        return None

    source.content_body = _unavailable
    files = _files(
        await _service(source).build_session_evidence_package(
            "session-1", OwnerScope.personal("user-1"), include_content=True
        )
    )

    assert not [name for name in files if name.startswith("execution/content/")]
    execution = json.loads(files["manifest.json"])["execution"]
    assert execution["content_omitted"] == [{"content_digest": D["j"], "reason": "unavailable"}]
    assert execution["content_truncated"] is False


@pytest.mark.parametrize("secret", [GITHUB_TOKEN, AWS_KEY])
@pytest.mark.parametrize("offset", [-30, -20, -10, -5, -1])
def test_short_text_is_redacted_before_truncation(secret, offset):
    # The secret straddles the 256-character cut: truncating first would leave
    # a prefix too short for the pattern to see.
    text = "x " * ((_TEXT_LIMIT + offset) // 2) + secret + " tail"
    out = _short(text)
    assert len(out) <= _TEXT_LIMIT
    assert secret[:12] not in out


def test_keys_are_redacted_and_collisions_are_kept_deterministically():
    pw = DB_PASSWORD
    value = {
        "PASSWORD=" + pw: 1,
        "PASSWORD=" + pw + "x": 2,
        "plain": 3,
    }
    first = _redact_strings(value)
    assert _redact_strings(dict(reversed(list(value.items())))) == first
    assert pw not in json.dumps(first)
    assert sorted(first.values()) == [1, 2, 3]
    assert any(key.endswith("#2") for key in first)


def test_many_colliding_keys_redact_in_linear_time():
    import time

    from app.application.services.execution_evidence_collector import (
        ExecutionEvidenceCollector,
    )

    # ~1.2 MB of keys that all redact to the same name. Quadratic suffixing
    # took ~45 s here; linear takes well under a second.
    keys = {f"PASSWORD={DB_PASSWORD}{index}": index for index in range(34_000)}
    body = json.dumps({"env": keys})
    ref = EvidenceContentRef("c", RUN, TOOL_ACTIVITY, "output", D["j"], len(body), False)

    started = time.perf_counter()
    data = ExecutionEvidenceCollector._content_file(ref, body)
    elapsed = time.perf_counter() - started

    assert elapsed < 5
    exported = json.loads(data)["body"]["env"]
    assert len(exported) == len(keys)
    assert DB_PASSWORD.encode() not in data


def test_real_suffixed_keys_are_not_overwritten_by_collisions():
    value = {"PASSWORD=" + DB_PASSWORD + "a": 1, "PASSWORD=" + DB_PASSWORD + "b": 2}
    redacted_name = next(iter(_redact_strings({"PASSWORD=" + DB_PASSWORD: 0})))
    value[redacted_name + "#2"] = 3
    result = _redact_strings(value)
    # Values under credential-named keys are redacted; every key survives.
    assert sorted(result) == sorted([redacted_name, redacted_name + "#2", redacted_name + "#3"])


def test_multiply_escaped_password_in_log_line_is_redacted():
    from app.application.services.execution_evidence_collector import redact_text

    pw = DB_PASSWORD
    # One to three escaping levels (bounded unescape passes).
    for level in (1, 2, 3):
        escape = "\\" * (2**level - 1)
        line = f'log {{{escape}"password{escape}": {escape}"{pw}{escape}"}}'
        assert pw not in redact_text(line), line
