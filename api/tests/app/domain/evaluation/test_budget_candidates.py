from dataclasses import dataclass

from app.domain.runtime_policy.execution import ModelResiliencePolicy


@dataclass
class Candidate:
    id: str
    provider: str
    eligible: bool = True
    thinking: bool = False


def test_shared_candidate_order_preserves_quota_defaults_and_thinking():
    from app.domain.models.inference_candidates import ordered_candidates

    primary = Candidate("primary", "a")
    items = [
        Candidate("cross", "b"),
        Candidate("plain", "a"),
        Candidate("think", "a", thinking=True),
        Candidate("missing", "a", eligible=False),
        Candidate("primary", "a"),
        Candidate("cross", "b"),
    ]
    assert [
        x.id
        for x in ordered_candidates(
            primary,
            items,
            ModelResiliencePolicy(),
            eligible=lambda x: x.eligible,
            thinking=lambda x: x.thinking,
            thinking_enabled=True,
        )
    ] == ["primary", "think", "plain", "cross"]
    assert ordered_candidates(
        primary,
        items,
        ModelResiliencePolicy(fallback_on_quota_exceeded=False),
        eligible=lambda x: True,
        thinking=lambda x: False,
        thinking_enabled=False,
    ) == [primary]


def test_frozen_runtime_candidates_resolve_only_published_ids_and_reject_current_drift():
    import asyncio

    from app.application.evaluation.budget_candidates import FrozenBudgetCandidates
    from app.domain.evaluation.budget_capabilities import BudgetInventory
    from app.domain.evaluation.configuration import digest
    from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

    first = resolved_chat_model(
        model_name="gpt-4.1-2025-04-14", base_url="https://api.openai.com/v1"
    )
    first.model.id = "fixed"
    inventory = BudgetInventory.model_validate(
        {
            "revision": "test",
            "endpoints": {
                first.endpoint.id: {"provider": "openai", "origin": first.base_url, "pool": "one"}
            },
            "profiles": [
                {
                    "endpoint_id": first.endpoint.id,
                    "model": first.model_name,
                    "profile": "openai-gpt41-chat-v1",
                }
            ],
        }
    )
    metadata = {
        "identity": {
            "model_id": first.id,
            "endpoint_id": first.endpoint.id,
            "configured_model": first.model_name,
            "provider": "openai",
            "endpoint_digest": digest(first.base_url),
        },
        "settings": first.model.settings.model_dump(mode="json"),
        "base_settings": first.model.settings.model_dump(mode="json"),
        "capabilities": first.capabilities.model_dump(mode="json"),
        "credential_configured": True,
    }
    from app.application.evaluation.budget_service import BudgetAuthority

    metadata.update(BudgetAuthority(inventory).configuration(metadata))
    authority = FrozenBudgetCandidates(
        inventory, {"inventory": inventory.fingerprint, "candidates": [metadata]}
    )

    class Resolver:
        async def resolve_chat(self, model_id, *, scope):
            assert model_id == "fixed"
            return first

        async def list_resolved_chat_models(self, **kwargs):
            raise AssertionError("frozen authority must never discover new fallbacks")

    assert (
        asyncio.run(
            authority.resolve(Resolver(), None, first, require_vision=False, thinking_enabled=False)
        )[0].id
        == "fixed"
    )
    first.model.model_name = "changed"
    import pytest

    with pytest.raises(ValueError, match="budget_candidate_changed"):
        asyncio.run(
            authority.resolve(Resolver(), None, first, require_vision=False, thinking_enabled=False)
        )


def test_configured_fixture_prices_survive_candidate_freezing_and_reject_drift():
    import asyncio
    from copy import deepcopy

    import pytest

    from app.application.evaluation.budget_candidates import FrozenBudgetCandidates
    from app.application.evaluation.budget_service import BudgetAuthority
    from app.domain.evaluation.budget_capabilities import BudgetInventory
    from app.domain.evaluation.configuration import ConfigSelection, digest
    from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

    model = resolved_chat_model(
        model_name="acceptance-chat",
        base_url="http://acceptance-inference:8080/v1",
        max_output_tokens=4096,
    )
    model.model.input_price_per_million = 1
    model.model.output_price_per_million = 2
    metadata = {
        "identity": {
            "model_id": model.id,
            "endpoint_id": model.endpoint.id,
            "configured_model": model.model_name,
            "provider": "openai",
            "endpoint_digest": digest(model.base_url),
        },
        "settings": model.model.settings.model_dump(mode="json"),
        "capabilities": model.capabilities.model_dump(mode="json"),
        "credential_configured": True,
        "extra_params_present": False,
        "price": {"input": 1, "output": 2},
    }
    inventory = BudgetInventory(revision="fixture", acceptance_fixture=True)
    proof = asyncio.run(
        BudgetAuthority(inventory).candidates_in_uow(
            None,
            None,
            ConfigSelection(model_id=model.id),
            metadata,
            policy=ModelResiliencePolicy(fallback_enabled=False, fallback_on_quota_exceeded=False),
        )
    )
    candidate = proof["candidates"][0]
    assert candidate["price"] == {"input": 1, "output": 2}
    assert candidate["money"] == "0.270336"
    frozen = FrozenBudgetCandidates(inventory, proof)
    assert frozen.primary(model).id == model.id
    assert frozen.for_context_model(output_tokens=4096) is frozen
    for invalid_output in (True, 4096.0, "4096", 255, 32769):
        with pytest.raises(ValueError, match="CONTEXT_MODEL_OUTPUT_INVALID"):
            frozen.for_context_model(output_tokens=invalid_output)
    capped = frozen.for_context_model(output_tokens=2048)
    assert capped.proof["context_subpurpose"] == "model"
    assert capped.proof["parent_candidate_proof_digest"] == digest(frozen.proof)
    assert capped.primary(model).model.settings.max_output_tokens == 2048
    assert capped.proof["candidates"][0]["identity"] == candidate["identity"]
    assert capped.proof["candidates"][0]["base_settings"] == candidate["base_settings"]
    assert frozen.proof["candidates"][0]["output"] == 4096
    with pytest.raises(ValueError, match="CONTEXT_OUTPUT_PROFILE_UNSUPPORTED"):
        frozen.for_context_model(output_tokens=8192)
    from app.domain.evaluation.context_profile import context_profiles

    main_profiles = context_profiles(frozen, output_tokens=4096)
    assert main_profiles[0].output_cap == 4096
    summary = frozen.for_context_summary(output_tokens=1024)
    assert summary.proof["parent_candidate_proof_digest"] == digest(frozen.proof)
    assert summary.proof["context_subpurpose"] == "summary"
    assert summary.proof["candidates"][0]["output"] == 1024
    assert frozen.proof["candidates"][0]["output"] == 4096
    assert summary.primary(model).model.settings.max_output_tokens == 1024
    assert (
        context_profiles(summary, output_tokens=1024)[0].identity_digest
        == main_profiles[0].identity_digest
    )
    with pytest.raises(ValueError, match="OUTPUT_PROFILE_UNSUPPORTED"):
        context_profiles(frozen, output_tokens=1024)
    tampered = deepcopy(proof)
    tampered["candidates"][0]["price"]["input"] = 0
    with pytest.raises(ValueError, match="budget_configuration_proof_unavailable"):
        FrozenBudgetCandidates(inventory, tampered)
    model.model.output_price_per_million = 3
    with pytest.raises(ValueError, match="budget_candidate_changed"):
        frozen.primary(model)


import pytest  # noqa: E402


@pytest.mark.parametrize(
    ("passthrough", "mode", "budget", "admitted"),
    [
        (True, "budget", 2048, True),
        (True, "adaptive", None, True),
        (False, "budget", 2048, False),
        (False, "adaptive", None, False),
        (True, None, None, False),
    ],
)
def test_p3_frozen_candidates_admit_thinking_only_when_all_declare_passthrough(
    passthrough, mode, budget, admitted
):
    import asyncio

    from app.application.evaluation.budget_candidates import FrozenBudgetCandidates
    from app.application.evaluation.budget_service import BudgetAuthority
    from app.domain.evaluation.budget_capabilities import BudgetInventory
    from app.domain.evaluation.configuration import digest
    from app.domain.models.inference import InferenceCapabilities, InferenceProvider
    from tests.app.infrastructure.external.llm.inference_model_factory import resolved_chat_model

    model = resolved_chat_model(
        provider=InferenceProvider.ANTHROPIC,
        model_name="claude-haiku-4-5-20251001",
        base_url="https://api.anthropic.com",
        capabilities=InferenceCapabilities(reasoning_passthrough=passthrough),
        max_output_tokens=4096,
    )
    model.model.id = "fixed"
    model.model.settings = model.model.settings.model_copy(
        update={"thinking_mode": mode, "thinking_budget_tokens": budget}
    )
    inventory = BudgetInventory.model_validate(
        {
            "revision": "test",
            "endpoints": {
                model.endpoint.id: {"provider": "anthropic", "origin": model.base_url, "pool": "a"}
            },
            "profiles": [
                {
                    "endpoint_id": model.endpoint.id,
                    "model": model.model_name,
                    "profile": "anthropic-haiku45-messages-v1",
                }
            ],
        }
    )
    metadata = {
        "identity": {
            "model_id": model.id,
            "endpoint_id": model.endpoint.id,
            "configured_model": model.model_name,
            "provider": "anthropic",
            "endpoint_digest": digest(model.base_url),
        },
        "settings": model.model.settings.model_dump(mode="json"),
        "base_settings": model.model.settings.model_dump(mode="json"),
        "capabilities": model.capabilities.model_dump(mode="json"),
        "credential_configured": True,
    }
    metadata.update(BudgetAuthority(inventory).configuration(metadata))
    authority = FrozenBudgetCandidates(
        inventory, {"inventory": inventory.fingerprint, "candidates": [metadata]}
    )

    class Resolver:
        async def resolve_chat(self, model_id, *, scope):
            return model

    def resolve():
        return asyncio.run(
            authority.resolve(Resolver(), None, model, require_vision=False, thinking_enabled=True)
        )

    if admitted:
        assert [item.id for item in resolve()] == ["fixed"]
        # Summaries never think; a model call keeps budget mode only while it fits,
        # and adaptive mode always.
        summary = authority.for_context_summary(output_tokens=1024)
        assert "thinking_mode" not in summary.proof["candidates"][0]["settings"]
        assert "thinking_budget_tokens" not in summary.proof["candidates"][0]["settings"]
        smaller = authority.for_context_model(output_tokens=2048)
        kept = smaller.proof["candidates"][0]["settings"]
        assert kept.get("thinking_mode") == ("adaptive" if mode == "adaptive" else None)
        assert "thinking_budget_tokens" not in kept
        larger = authority.for_context_model(output_tokens=8192)
        assert larger.proof["candidates"][0]["settings"].get("thinking_budget_tokens") == budget
        assert larger.proof["candidates"][0]["settings"]["thinking_mode"] == mode
    else:
        with pytest.raises(ValueError, match="budget_input_mode_unsupported"):
            resolve()


def test_p3_thinking_budget_setting_is_bounded_and_digest_neutral_when_unset():
    from app.domain.evaluation.configuration import digest
    from app.domain.models.inference import ChatModelSettings, fit_thinking_budget

    plain = ChatModelSettings(max_output_tokens=4096)
    assert plain.model_dump(mode="json") == {
        "kind": "chat",
        "temperature": 0.7,
        "max_output_tokens": 4096,
    }
    assert digest(plain.model_dump(mode="json")) == digest(
        {"kind": "chat", "temperature": 0.7, "max_output_tokens": 4096}
    )
    assert ChatModelSettings(
        max_output_tokens=4096, thinking_mode="budget", thinking_budget_tokens=2048
    )
    assert ChatModelSettings(thinking_mode="adaptive").model_dump(mode="json")["thinking_mode"] == (
        "adaptive"
    )
    for budget in (1023, 4096, 5000):
        with pytest.raises(ValueError, match="thinking_budget_tokens"):
            ChatModelSettings(
                max_output_tokens=4096, thinking_mode="budget", thinking_budget_tokens=budget
            )
    for invalid in (
        {"thinking_mode": "budget"},
        {"thinking_budget_tokens": 2048},
        {"thinking_mode": "adaptive", "thinking_budget_tokens": 2048},
    ):
        with pytest.raises(ValueError, match="thinking_mode budget"):
            ChatModelSettings(max_output_tokens=4096, **invalid)
    with pytest.raises(ValueError, match="thinking_mode"):
        ChatModelSettings(thinking_mode="enabled")
    fitted = {"max_output_tokens": 4096, "thinking_mode": "budget", "thinking_budget_tokens": 2048}
    assert fit_thinking_budget(fitted) == fitted
    assert fit_thinking_budget({**fitted, "max_output_tokens": 2048}) == {"max_output_tokens": 2048}
    assert fit_thinking_budget(fitted, keep=False) == {"max_output_tokens": 4096}
    adaptive = {"max_output_tokens": 1024, "thinking_mode": "adaptive"}
    assert fit_thinking_budget(adaptive) == adaptive
    assert fit_thinking_budget(adaptive, keep=False) == {"max_output_tokens": 1024}
