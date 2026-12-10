"""Receipt-authorized usage phases; public cuts never inspect later settlement."""

import asyncio
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import event as sa_event
from sqlalchemy import text

from app.application.execution.view_facts import STORED_TOKENS_KEY, ProjectionFact, safe_text
from app.domain.execution.commands import CommandEnvelope
from app.infrastructure.observability.execution_metrics import (
    observe_model_ttft,
    record_stream_result_mismatch,
)
from app.infrastructure.observability.llm_metrics import record_llm_tokens
from app.infrastructure.security.db_authorization import configure_session_authorization


def params(event):
    return {
        "identity": str(event.internal_payload["call_identity"]),
        "phase": event.internal_payload["phase"],
        "run": UUID(event.stream_id),
        "owner": event.owner_user_id,
        "team": event.team_id,
    }


async def authorize_usage(session, command):
    p = {
        "identity": str(command.payload["call_identity"]),
        "phase": command.payload["phase"],
        "run": UUID(command.stream_id),
        "owner": command.owner_user_id,
        "team": command.team_id,
    }
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": "usage-publication:" + str(p["run"]) + ":" + p["identity"]},
    )
    return (
        (
            await session.execute(
                text("""SELECT d.*,p.event_position FROM execution_model_dispatches d
      LEFT JOIN execution_usage_publications p ON p.scope_key=d.scope_key AND p.call_identity=d.call_identity AND p.phase=:phase
      WHERE d.call_identity=:identity AND d.run_id=:run AND d.owner_user_id IS NOT DISTINCT FROM :owner AND d.team_id IS NOT DISTINCT FROM :team
      AND (:phase='dispatch' OR (EXISTS(SELECT 1 FROM execution_model_settlements s WHERE s.scope_key=d.scope_key AND s.call_identity=d.call_identity)
      AND EXISTS(SELECT 1 FROM execution_usage_publications q WHERE q.scope_key=d.scope_key AND q.call_identity=d.call_identity AND q.phase='dispatch')))"""),
                p,
            )
        )
        .mappings()
        .one_or_none()
    )


async def mark_usage_publication(session, event):
    await session.execute(
        text("""INSERT INTO execution_usage_publications(call_identity,phase,event_id,event_position,owner_user_id,team_id,created_by)
    VALUES (:identity,:phase,:event,:position,:owner,:team,'execution-usage')"""),
        {**params(event), "event": event.event_id, "position": event.position},
    )


async def project_usage(session, *, event, observation):
    p = {**params(event), "event": event.event_id, "position": event.position}
    row = (
        (
            await session.execute(
                text("""SELECT d.*,c.body,c.purpose,s.fact,s.replayed AS settled_replayed FROM execution_model_dispatches d
    JOIN execution_configurations c ON c.scope_key=d.scope_key AND c.id=d.configuration_id
    JOIN execution_usage_publications p ON p.scope_key=d.scope_key AND p.call_identity=d.call_identity AND p.phase=:phase AND p.event_id=:event AND p.event_position=:position
    LEFT JOIN execution_model_settlements s ON s.scope_key=d.scope_key AND s.call_identity=d.call_identity AND :phase='settlement'
    WHERE d.run_id=:run AND d.call_identity=:identity AND d.owner_user_id IS NOT DISTINCT FROM :owner AND d.team_id IS NOT DISTINCT FROM :team"""),
                p,
            )
        )
        .mappings()
        .one()
    )
    # Dispatch phase is ALWAYS unknown even if a later settlement already exists.
    fact = row["fact"] or {}
    usage = fact.get("usage", {})
    import json

    coverage = {
        "phase": p["phase"],
        "configuration_revision": row["configuration_id"],
        "version_unpinned": fact.get("version_unpinned", True),
        "categories": usage,
        "call_kind": "context_summary"
        if row["body"].get("context_summary")
        else "main_answer"
        if row["body"].get("context_manifest")
        else "other",
    }
    latency = usage.get("latency") if isinstance(usage.get("latency"), dict) else {}
    # The settlement row carries the replay marker; before it, the dispatch row does.
    replayed = bool(
        row["settled_replayed"] if row["settled_replayed"] is not None else row["replayed"]
    )
    # Durable first-write guard for metrics: only the first settlement-phase
    # write of this call may count, so a re-projection or rebuild (higher
    # revision, same settled fact) never double-counts.
    previously_settled = (
        await session.scalar(
            text(
                "SELECT coverage->>'phase'='settlement' FROM execution_usage_facts "
                "WHERE call_identity=:identity AND run_id=:run"
            ),
            p,
        )
    ) is True
    written = await session.execute(
        text("""INSERT INTO execution_usage_facts(id,call_identity,run_id,activity_id,attempt_id,purpose,model_revision,input_tokens,output_tokens,price_revision,cost_usd,coverage,occurred_at,revision,
    cache_read_tokens,cache_write_tokens,queue_wait_ms,ttft_ms,stream_ms,total_ms,replayed,owner_user_id,team_id,created_by)
    VALUES (:id,:identity,:run,:activity,:attempt,:purpose,:model,:input,:output,:price,:cost,CAST(:coverage AS jsonb),:occurred,:revision,
    :cache_read,:cache_write,:queue_wait,:ttft,:stream,:total,:replayed,:owner,:team,'execution-usage')
    ON CONFLICT(scope_key,call_identity) DO UPDATE SET model_revision=EXCLUDED.model_revision,input_tokens=EXCLUDED.input_tokens,output_tokens=EXCLUDED.output_tokens,
    price_revision=EXCLUDED.price_revision,cost_usd=EXCLUDED.cost_usd,coverage=EXCLUDED.coverage,revision=EXCLUDED.revision,
    cache_read_tokens=EXCLUDED.cache_read_tokens,cache_write_tokens=EXCLUDED.cache_write_tokens,queue_wait_ms=coalesce(execution_usage_facts.queue_wait_ms,EXCLUDED.queue_wait_ms),
    ttft_ms=EXCLUDED.ttft_ms,stream_ms=EXCLUDED.stream_ms,total_ms=EXCLUDED.total_ms,replayed=EXCLUDED.replayed
    WHERE execution_usage_facts.revision<EXCLUDED.revision
    RETURNING id"""),
        {
            **p,
            "id": UUID(p["identity"]),
            "activity": row["activity_id"],
            "attempt": row["attempt_id"],
            "purpose": row["purpose"],
            "model": fact.get("model_revision"),
            "input": usage.get("prompt_tokens"),
            "output": usage.get("completion_tokens"),
            "price": row["body"].get("price_revision"),
            "cost": Decimal(fact["cost_usd"]) if fact.get("cost_usd") is not None else None,
            "coverage": json.dumps(coverage),
            "occurred": row["created_at"],
            "revision": observation.projection_revision,
            "cache_read": _count(usage.get("cache_read_tokens")),
            "cache_write": _count(usage.get("cache_write_tokens")),
            "queue_wait": await _queue_wait_ms(session, row),
            "ttft": _count(latency.get("ttft_ms")),
            "stream": _count(latency.get("stream_ms")),
            "total": _count(latency.get("total_ms")),
            "replayed": replayed,
        },
    )
    # Replayed sends consumed no provider tokens: they never enter provider metrics.
    if (
        p["phase"] == "settlement"
        and not replayed
        and not previously_settled
        and written.first() is not None
    ):
        _pending_metrics(session).append(
            lambda: _record_settlement_metrics(row["body"], usage, latency)
        )
    # Known subtotals are labelled; an unknown call prevents complete totals.
    records = (
        (
            await session.execute(
                text(
                    "SELECT purpose,attempt_id,model_revision,input_tokens,output_tokens,cost_usd,coverage,"
                    "cache_read_tokens,cache_write_tokens,queue_wait_ms,ttft_ms,stream_ms,total_ms,replayed "
                    "FROM execution_usage_facts WHERE run_id=:run AND owner_user_id IS NOT DISTINCT FROM :owner AND team_id IS NOT DISTINCT FROM :team"
                ),
                p,
            )
        )
        .mappings()
        .all()
    )
    summary = usage_summary(records)
    body = row["body"]
    config = {
        "configuration_revision": row["configuration_id"],
        "model_revision": fact.get("model_revision"),
        "prompt_revision": body.get("prompt", {}).get("template_revision"),
        "tool_contract_revision": body.get("tools", {}).get("fingerprint"),
        "temperature": body.get("settings", {}).get("temperature"),
        "version_unpinned": fact.get("version_unpinned", True),
    }
    patch = {"usage": summary, "purpose": row["purpose"], "configuration": config}
    if replayed:
        # replay_full Runs keep the recorded source type; their cassette sends
        # are what distinguish them from tool-only recorded replay.
        patch["execution_mode"] = "replay_full"
    public = ProjectionFact(
        event.position, 0, None, "run", str(row["run_id"]), patch, "formal"
    ).playback_patch()
    facts = []
    if row["attempt_id"] is not None:
        # The dispatching attempt is the Step; it sums its own calls (fallbacks).
        attempt_records = [r for r in records if r["attempt_id"] == row["attempt_id"]]
        facts.append(
            ProjectionFact(
                event.position,
                0,
                None,
                "step",
                row["attempt_id"],
                {
                    STORED_TOKENS_KEY: _tokens(attempt_records),
                    "latency": _latency(attempt_records, sum_queue=False),
                },
                "formal",
            ).playback_patch()
        )
    observation.public_payload = {
        **observation.public_payload,
        "facts": [*observation.public_payload["facts"], *facts, public],
    }
    await session.execute(
        text(
            "UPDATE execution_view_runs SET purpose=:purpose,configuration=CAST(:configuration AS jsonb),configuration_revision=:config_id,model_revision=:model WHERE run_id=:run"
        ),
        {
            **p,
            "usage": json.dumps(summary),
            "purpose": row["purpose"],
            "configuration": json.dumps(config),
            "config_id": row["configuration_id"],
            "model": fact.get("model_revision"),
        },
    )
    await session.flush()


_METRICS_KEY = "execution_usage_pending_metrics"


def _pending_metrics(session):
    """Metric observations buffered until the surrounding transaction commits.

    A rollback (and the retry that follows) must not leave counted usage
    behind, so observations are emitted from ``after_commit`` and dropped on
    any rollback of the owning session.
    """
    pending = session.info.get(_METRICS_KEY)
    if pending is None:
        pending = session.info[_METRICS_KEY] = []
        sync = session.sync_session

        def flush(_session):
            emitted, pending[:] = list(pending), []
            for emit in emitted:
                emit()

        sa_event.listen(sync, "after_commit", flush)
        sa_event.listen(sync, "after_soft_rollback", lambda _s, _t: pending.clear())
    return pending


def _record_settlement_metrics(body, usage, latency):
    # Labels use the configured identity, never the provider-reported model
    # revision (unbounded cardinality); revisions stay in the DB facts.
    model = safe_text(body.get("configured_model"), 255) or "unknown"
    provider = safe_text(body.get("provider") or usage.get("provider"), 64) or "unknown"
    record_llm_tokens(model, usage)
    ttft = _count(latency.get("ttft_ms"))
    if ttft is not None:
        observe_model_ttft(provider, ttft / 1000)
    if usage.get("total_consistent") is False:
        record_stream_result_mismatch(provider)


def _count(value):
    return value if type(value) is int and value >= 0 else None


async def _queue_wait_ms(session, dispatch):
    """ActivityCallStarted − ActivityRequested from the activity projection.

    The projection holds only the latest attempt, so the value is reported
    only while that row is this dispatch's own attempt: same generation, the
    attempt counter equal to the claim, and the call start of this exact
    attempt Step (claims that never started skew the counter). Anything else
    is unknown (None), never another attempt's number.
    """
    times = (
        await session.execute(
            text(
                "SELECT a.created_at,a.started_at FROM execution_activity_projection a "
                "JOIN execution_view_steps s ON s.run_id=a.run_id AND s.step_id=:attempt AND s.started_at=a.started_at "
                "WHERE a.activity_id=:activity AND a.run_id=:run AND a.generation=:generation AND a.attempt=:claim"
            ),
            {
                "activity": dispatch["activity_id"],
                "run": dispatch["run_id"],
                "attempt": dispatch["attempt_id"],
                "generation": dispatch["generation"],
                "claim": dispatch["claim_generation"],
            },
        )
    ).one_or_none()
    if times is None or times.created_at is None or times.started_at is None:
        return None
    waited = int((times.started_at - times.created_at).total_seconds() * 1000)
    return waited if waited >= 0 else None


def _known_sum(values):
    """Sum of reported values; None (unknown) when no call reported one."""
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _tokens(items):
    return {
        "input": _known_sum(r["input_tokens"] for r in items),
        "output": _known_sum(r["output_tokens"] for r in items),
        "cache_read": _known_sum(r.get("cache_read_tokens") for r in items),
        "cache_write": _known_sum(r.get("cache_write_tokens") for r in items),
    }


def _latency(items, *, sum_queue=True):
    # Fallback sends of one attempt share a single queue wait: count it once.
    waits = {}
    for r in items:
        if r.get("queue_wait_ms") is not None:
            waits.setdefault(r.get("attempt_id"), r.get("queue_wait_ms"))
    latency = {
        "queue_wait_ms": _known_sum(waits.values())
        if sum_queue
        else next(iter(waits.values()), None),
        "ttft_ms": _known_sum(r.get("ttft_ms") for r in items),
        "stream_ms": _known_sum(r.get("stream_ms") for r in items),
        "total_ms": _known_sum(r.get("total_ms") for r in items),
    }
    return latency if any(value is not None for value in latency.values()) else None


def usage_summary(records):
    """Group only published facts; unknown calls never become zero-cost facts."""

    def counts(items):
        return {
            "calls": len(items),
            "unknown_usage_calls": sum(
                r["input_tokens"] is None or r["output_tokens"] is None for r in items
            ),
            "unknown_cost_calls": sum(r["cost_usd"] is None for r in items),
            "known_input_count": sum(r["input_tokens"] or 0 for r in items),
            "known_output_count": sum(r["output_tokens"] or 0 for r in items),
            "known_cost_usd": str(sum((r["cost_usd"] or Decimal(0) for r in items), Decimal(0))),
            STORED_TOKENS_KEY: _tokens(items),
            "latency": _latency(items),
            "replayed_calls": sum(bool(r.get("replayed")) for r in items),
        }

    summary = {}
    for purpose in ("production", "evaluation_subject", "evaluation_judge", "unknown"):
        items = [r for r in records if r["purpose"] == purpose]
        if not items:
            continue
        groups = {}
        for item in items:
            kind = item["coverage"].get("call_kind", "other")
            if kind not in {"main_answer", "context_summary"}:
                kind = "other"
            groups.setdefault(kind, []).append(item)
        models = {}
        for item in items:
            models.setdefault(safe_text(item.get("model_revision"), 255) or "unknown", []).append(
                item
            )
        summary[purpose] = {
            **counts(items),
            "groups": {key: counts(group) for key, group in groups.items()},
            "by_model": {key: counts(group) for key, group in models.items()},
        }
    return summary


class ExecutionUsageMaintenance:
    def __init__(self, *, session_factory, authorization, handler, receipt_timeout=5):
        self.sessions, self.authorization, self.handler = session_factory, authorization, handler
        if receipt_timeout <= 0:
            raise ValueError("invalid usage receipt timeout")
        self.receipt_timeout = receipt_timeout

    async def process_pending(self, *, limit=100):
        if not 1 <= limit <= 1000:
            raise ValueError("invalid usage maintenance limit")
        async with self.sessions() as session:
            await configure_session_authorization(session, self.authorization)
            rows = (
                (
                    await session.execute(
                        text("""SELECT d.*,CASE WHEN p.call_identity IS NULL THEN 'dispatch' ELSE 'settlement' END AS phase
            FROM execution_model_dispatches d LEFT JOIN execution_usage_publications p ON p.scope_key=d.scope_key AND p.call_identity=d.call_identity AND p.phase='dispatch'
            LEFT JOIN execution_usage_delivery retry ON retry.scope_key=d.scope_key AND retry.call_identity=d.call_identity AND retry.phase=CASE WHEN p.call_identity IS NULL THEN 'dispatch' ELSE 'settlement' END
            WHERE (retry.call_identity IS NULL OR (NOT retry.quarantined AND retry.next_attempt_at<=clock_timestamp())) AND (p.call_identity IS NULL OR (EXISTS(SELECT 1 FROM execution_model_settlements s WHERE s.scope_key=d.scope_key AND s.call_identity=d.call_identity)
            AND NOT EXISTS(SELECT 1 FROM execution_usage_publications q WHERE q.scope_key=d.scope_key AND q.call_identity=d.call_identity AND q.phase='settlement')))
            ORDER BY d.created_at,d.call_identity LIMIT :limit"""),
                        {"limit": limit},
                    )
                )
                .mappings()
                .all()
            )
        emitted = 0
        for row in rows:
            command = CommandEnvelope(
                command_id=uuid5(
                    NAMESPACE_URL,
                    "usage:" + row["scope_key"] + ":" + row["call_identity"] + ":" + row["phase"],
                ),
                command_type="RecordModelUsage",
                command_schema_version=1,
                stream_type="run",
                stream_id=str(row["run_id"]),
                owner_user_id=row["owner_user_id"],
                team_id=row["team_id"],
                correlation_id=row["run_id"],
                causation_id=None,
                issued_at=row["created_at"],
                payload={"call_identity": row["call_identity"], "phase": row["phase"]},
            )
            try:
                async with asyncio.timeout(self.receipt_timeout):
                    result = await self.handler.handle(command)
                if result.status == "accepted":
                    emitted += 1
                    continue
                error_code = "publication_" + result.status
            except Exception as error:  # noqa: BLE001 - isolate each durable receipt, preserving cancellation
                error_code = "timeout" if isinstance(error, TimeoutError) else "publication_error"
            # Operational retries are separate from immutable provider evidence.
            # Every new transaction establishes its own kernel authorization.
            async with self.sessions() as session:
                await configure_session_authorization(session, self.authorization)
                await session.execute(
                    text("""INSERT INTO execution_usage_delivery(call_identity,phase,failures,next_attempt_at,last_error_code,owner_user_id,team_id,created_by)
                    VALUES (:identity,:phase,1,clock_timestamp()+INTERVAL '1 second',:code,:owner,:team,'execution-usage')
                    ON CONFLICT(scope_key,call_identity,phase) DO UPDATE SET failures=execution_usage_delivery.failures+1,
                    next_attempt_at=clock_timestamp()+INTERVAL '1 second'*least(60,power(2,execution_usage_delivery.failures)),
                    quarantined=execution_usage_delivery.failures+1>=5,last_error_code=EXCLUDED.last_error_code,updated_at=clock_timestamp()"""),
                    {
                        "identity": row["call_identity"],
                        "phase": row["phase"],
                        "code": error_code,
                        "owner": row["owner_user_id"],
                        "team": row["team_id"],
                    },
                )
                await session.commit()
        return {"emitted": emitted}
