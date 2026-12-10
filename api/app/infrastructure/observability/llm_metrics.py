from dataclasses import dataclass, field

from prometheus_client import Counter

LLM_TOKENS_TOTAL = Counter(
    "llm_tokens_total",
    "Provider-reported model tokens by model and type",
    ("model", "type"),
)
_TOKEN_USAGE_KEYS = (
    ("input", "prompt_tokens"),
    ("output", "completion_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
)


def record_llm_tokens(model: str, usage: dict) -> None:
    """Count the four token types; an unknown (None/invalid) value records nothing."""
    for token_type, key in _TOKEN_USAGE_KEYS:
        value = usage.get(key)
        if type(value) is int and value > 0:
            LLM_TOKENS_TOTAL.labels(model=model or "unknown", type=token_type).inc(value)


@dataclass
class LLMMetricsSnapshot:
    multimodal_request_total: int = 0
    multimodal_fallback_total: int = 0
    multimodal_fallback_by_reason: dict[str, int] = field(default_factory=dict)
    multimodal_image_bytes_total: int = 0
    multimodal_image_count: int = 0

    @property
    def multimodal_image_bytes_avg(self) -> float:
        if self.multimodal_image_count == 0:
            return 0.0
        return self.multimodal_image_bytes_total / self.multimodal_image_count


_metrics = LLMMetricsSnapshot()


def record_multimodal_request(image_bytes: int = 0, image_count: int = 0) -> None:
    _metrics.multimodal_request_total += 1
    _metrics.multimodal_image_bytes_total += image_bytes
    _metrics.multimodal_image_count += image_count


def record_multimodal_fallback(reason: str) -> None:
    _metrics.multimodal_fallback_total += 1
    _metrics.multimodal_fallback_by_reason[reason] = (
        _metrics.multimodal_fallback_by_reason.get(reason, 0) + 1
    )


def get_llm_metrics_snapshot() -> LLMMetricsSnapshot:
    return _metrics


_resilience_counters: dict[str, int] = {}


def record_llm_resilience_event(event: str, model_id: str, provider: str) -> None:
    key = f"{event}:{provider}:{model_id}"
    _resilience_counters[key] = _resilience_counters.get(key, 0) + 1


def get_resilience_metrics_snapshot() -> dict[str, int]:
    return dict(_resilience_counters)
