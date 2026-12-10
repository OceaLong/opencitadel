"""Every chat candidate a thinking Run may dispatch to."""

from datetime import UTC, datetime

from app.domain.models.inference_candidates import ordered_candidates


class ReasoningCandidates:
    """Primary model plus its policy-eligible fallbacks (resolved models), in dispatch order.

    Admission rejects thinking unless all of them declare reasoning passthrough,
    so a fallback can never silently drop or mangle signed reasoning blocks.
    """

    def __init__(self, *, models, policy_reader, clock=lambda: datetime.now(UTC)):
        self._models, self._policy_reader, self._clock = models, policy_reader, clock

    async def __call__(self, scope, model_id):
        primary = await self._models.resolve_chat(model_id, scope=scope)
        active = await self._policy_reader.active_execution(require_fresh=True, now=self._clock())
        policy = active.revision.policy.model_resilience
        fallback = policy.fallback_enabled or policy.fallback_on_quota_exceeded
        models = await self._models.list_resolved_chat_models(scope=scope) if fallback else ()
        chain = ordered_candidates(
            primary,
            models,
            policy,
            # Same eligibility as the frozen context candidate proof.
            eligible=lambda item: item.provider.value == "ollama" or bool(item.credential.strip()),
            thinking=lambda _item: False,
            thinking_enabled=False,
        )
        return tuple(chain)
