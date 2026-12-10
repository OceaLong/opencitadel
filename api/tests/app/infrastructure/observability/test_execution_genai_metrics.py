"""Phase-5 GenAI metrics: exact names, token typing, unknown-never-zero."""

from uuid import uuid4

from prometheus_client import REGISTRY

from app.infrastructure.execution.postgres_formal_projector import _MetricsPass
from app.infrastructure.observability.execution_metrics import (
    observe_model_ttft,
    observe_round_parallelism,
    record_policy_decision,
    record_stream_result_mismatch,
)
from app.infrastructure.observability.llm_metrics import record_llm_tokens


def _value(name: str, labels: dict | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_new_metrics_registered_with_exact_names():
    names = {m.name for m in REGISTRY.collect()}
    assert {
        "execution_model_ttft_seconds",
        "execution_round_parallelism",
        "execution_policy_decisions",
        "execution_stream_result_mismatch",
        "llm_tokens",
    } <= names


def test_record_llm_tokens_splits_four_types():
    model = "m-" + uuid4().hex
    before = {
        t: _value("llm_tokens_total", {"model": model, "type": t})
        for t in ("input", "output", "cache_read", "cache_write")
    }
    record_llm_tokens(
        model,
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "cache_read_tokens": 60,
            "cache_write_tokens": None,
        },
    )
    after = {t: _value("llm_tokens_total", {"model": model, "type": t}) for t in before}
    assert after["input"] - before["input"] == 100
    assert after["output"] - before["output"] == 20
    assert after["cache_read"] - before["cache_read"] == 60
    assert after["cache_write"] == before["cache_write"] == 0


def test_policy_decision_without_tier_uses_unknown():
    before = _value("execution_policy_decisions_total", {"decision": "approved", "tier": "unknown"})
    record_policy_decision("approved")
    assert (
        _value("execution_policy_decisions_total", {"decision": "approved", "tier": "unknown"})
        - before
        == 1
    )


def test_ttft_parallelism_and_mismatch_record():
    provider = "p-" + uuid4().hex
    observe_model_ttft(provider, 0.3)
    assert _value("execution_model_ttft_seconds_count", {"provider": provider}) == 1
    record_stream_result_mismatch(provider)
    assert _value("execution_stream_result_mismatch_total", {"provider": provider}) == 1
    before = _value("execution_round_parallelism_count")
    observe_round_parallelism(3)
    assert _value("execution_round_parallelism_count") - before == 1


class _Event:
    def __init__(self, event_type, payload):
        self.event_type, self.public_payload = event_type, payload


def test_metrics_pass_counts_declared_round_batches_only():
    mp = _MetricsPass()
    for event in (
        _Event("RoundBatchDeclared", {"call_order": ["a", "b", "c"]}),
        _Event("ActivityRequested", {"activity_type": "tool.call"}),  # no declaration: nothing
        _Event("RoundBatchDeclared", {"call_order": ["d"]}),
        _Event("ApprovalDecided", {"decision": "approved"}),
    ):
        mp.observe(event)
    before = _value("execution_round_parallelism_count")
    mp.flush()
    assert mp.rounds == [3, 1]
    assert _value("execution_round_parallelism_count") - before == 2
    assert mp.decisions == [("approved", "unknown")]
