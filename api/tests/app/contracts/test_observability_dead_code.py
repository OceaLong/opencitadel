import dataclasses
import importlib
import importlib.util

import pytest

from app.composition.shared import SharedServices


@pytest.mark.parametrize(
    "module",
    [
        "app.infrastructure.observability.otel_adapter",
        "app.infrastructure.observability.agent_tracer",
        "app.domain.external.observability",
    ],
)
def test_removed_observability_modules_are_gone(module: str) -> None:
    assert importlib.util.find_spec(module) is None
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


@pytest.mark.parametrize("module", ["core.otel", "app.observability.otel"])
def test_removed_observability_functions_are_gone(module: str) -> None:
    mod = importlib.import_module(module)
    for name in ("record_agent_step", "record_llm_tokens", "record_agent_cancel"):
        assert not hasattr(mod, name)
    assert callable(mod.get_tracer)
    assert callable(mod.setup_observability)


def test_core_otel_dead_counters_are_gone() -> None:
    mod = importlib.import_module("core.otel")
    for name in (
        "_agent_step_counter",
        "_llm_token_counter",
        "_llm_cached_token_counter",
        "_agent_cancel_counter",
    ):
        assert not hasattr(mod, name)


def test_shared_services_has_no_observability_field() -> None:
    assert "observability" not in {f.name for f in dataclasses.fields(SharedServices)}
