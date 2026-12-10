"""Model settings API: a warning when the configured thinking mode is not sent as-is."""

from app.domain.models.inference import ChatModelSettings, EmbeddingModelSettings, InferenceModel
from app.interfaces.schemas.inference import InferenceModelResponse


def _model(name, **settings):
    return InferenceModel(model_name=name, settings=ChatModelSettings(**settings))


def test_budget_on_adaptive_only_model_is_flagged():
    response = InferenceModelResponse.from_domain(
        _model("claude-opus-5-5", thinking_mode="budget", thinking_budget_tokens=4096)
    )
    assert response.thinking_compatibility is not None
    assert response.thinking_compatibility.model_dump() == {
        "configured_mode": "budget",
        "effective_mode": "adaptive",
        "effective_budget_tokens": None,
        "reason": "budget_unsupported",
    }


def test_adaptive_on_budget_only_model_is_flagged_with_the_default_budget():
    response = InferenceModelResponse.from_domain(
        _model("claude-haiku-4-5-20251001", thinking_mode="adaptive")
    )
    assert response.thinking_compatibility.effective_mode == "budget"
    assert response.thinking_compatibility.effective_budget_tokens == 2048


def test_compatible_or_unset_thinking_has_no_warning():
    for model in (
        _model("claude-opus-5-5", thinking_mode="adaptive"),
        _model("claude-sonnet-4-6", thinking_mode="budget", thinking_budget_tokens=2048),
        _model("claude-opus-5-5"),
        InferenceModel(kind="embedding", settings=EmbeddingModelSettings()),
    ):
        response = InferenceModelResponse.from_domain(model)
        assert response.thinking_compatibility is None
        assert "thinking_compatibility" in response.model_dump()
