"""Pairwise preference results and their bootstrap win-rate summary.

A preference is always stored in the canonical (config_a, config_b) orientation,
never in the order the two answers were presented to the Judge.
"""

import hashlib
import random
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.dataset import ImmutableModel

Preference = Literal["a", "b", "tie"]
PREFERENCE_DIMENSION = "preference"
# The fixed v1 Judge protocol scores one 0..4 dimension; its anchors are the
# five-point A/B scale in presentation order (A = subject_a, B = subject_b).
PREFERENCE_ANCHORS = (
    "Answer A is clearly better than answer B.",
    "Answer A is somewhat better than answer B.",
    "Neither answer is better; they are equivalent in quality.",
    "Answer B is somewhat better than answer A.",
    "Answer B is clearly better than answer A.",
)
PAIRWISE_NOTE = (
    "Compare two answers to the same task. subject_a is answer A and subject_b is "
    "answer B. Weigh them against the criteria, then score the single preference "
    "dimension on its anchors: 0-1 prefer A, 2 tie, 3-4 prefer B."
)


class PairwiseResult(ImmutableModel):
    id: UUID
    batch_id: UUID
    case_revision_id: UUID
    repetition: int = Field(default=0, ge=0)
    config_a: UUID
    config_b: UUID
    preference: Preference
    reason: str = Field(min_length=1, max_length=2000)
    swapped: bool = False
    judge_run_id: UUID
    evaluation_revision: int = Field(ge=1)


class PairwiseResultView(ImmutableModel):
    """Read metadata only: the Judge's private reason is never listed."""

    id: UUID
    case_revision_id: UUID
    repetition: int
    config_a: UUID
    config_b: UUID
    preference: Preference
    swapped: bool
    judge_run_id: UUID
    evaluation_revision: int


class PairwiseSummary(ImmutableModel):
    """config_a's record against config_b; a tie counts as half a win."""

    wins: int = Field(ge=0)
    losses: int = Field(ge=0)
    ties: int = Field(ge=0)
    rate: float | None
    ci_low: float | None
    ci_high: float | None


class PairwisePairSummary(PairwiseSummary):
    config_a: UUID
    config_b: UUID


class PairwisePage(ImmutableModel):
    pairs: tuple[PairwisePairSummary, ...]
    results: tuple[PairwiseResultView, ...]


_POINTS = {"a": 1.0, "tie": 0.5, "b": 0.0}


def pairwise_win_rate(results, *, seed: int = 0, resamples: int = 1000) -> PairwiseSummary:
    """Point estimate plus a deterministic 95% percentile bootstrap interval."""
    if type(resamples) is not int or resamples < 1:
        raise ValueError("invalid_resamples")
    points = [_POINTS[r.preference] for r in results]
    wins = sum(r.preference == "a" for r in results)
    losses = sum(r.preference == "b" for r in results)
    ties = len(points) - wins - losses
    if not points:
        return PairwiseSummary(wins=0, losses=0, ties=0, rate=None, ci_low=None, ci_high=None)
    rate = sum(points) / len(points)
    rng = random.Random(seed)
    samples = sorted(
        sum(rng.choices(points, k=len(points))) / len(points) for _ in range(resamples)
    )
    low = samples[int(0.025 * (resamples - 1))]
    high = samples[round(0.975 * (resamples - 1))]
    return PairwiseSummary(
        wins=wins,
        losses=losses,
        ties=ties,
        rate=rate,
        ci_low=min(low, rate),
        ci_high=max(high, rate),
    )


def presentation_swapped(seed: int, case_revision_id, config_a, config_b, repetition: int) -> bool:
    """Seeded, reproducible A/B order: True presents config_b's answer as subject_a."""
    key = f"{seed}:pairwise:{case_revision_id}:{config_a}:{config_b}:{repetition}"
    return hashlib.sha256(key.encode()).digest()[0] & 1 == 1


def canonical_preference(presented: Preference, swapped: bool) -> Preference:
    """Map a preference in presentation order back to (config_a, config_b)."""
    if not swapped or presented == "tie":
        return presented
    return "b" if presented == "a" else "a"


def pairwise_subject_digest(materials, pairing) -> str:
    """Both subjects in presented order plus the intent's recorded swap and sides."""
    return digest(
        {
            "pairwise": {
                "subject_a": materials["subject_a"],
                "subject_b": materials["subject_b"],
                "swapped": pairing["swapped"],
                "config_a": pairing["config_a"],
                "config_b": pairing["config_b"],
            }
        }
    )
