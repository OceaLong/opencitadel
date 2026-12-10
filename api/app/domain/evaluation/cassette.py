"""Model cassette value objects: physical send identity -> redacted response or rejection."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_serializer, model_validator

from app.domain.evaluation.configuration import digest
from app.domain.evaluation.dataset import ImmutableModel

_DIGEST = r"^[0-9a-f]{64}$"


class CassetteRejection(ImmutableModel):
    """A conclusive native rejection; replayed as an HTTP status error, never as text."""

    status: int = Field(ge=400, le=599)
    code: str = Field(min_length=1, max_length=64)


class CassetteResponse(ImmutableModel):
    content: str | None = None
    tool_calls: tuple[dict, ...] = ()
    usage: dict | None = None
    finish_reason: str | None = None
    response_model: str | None = None
    reasoning_ref: str | None = Field(default=None, pattern=_DIGEST)


class CassetteEntry(ImmutableModel):
    ordinal: int = Field(ge=0)
    logical_identity: str = Field(min_length=1)
    attempt: int = Field(ge=0)
    fallback_ordinal: int = Field(ge=0)
    native_payload_digest: str = Field(pattern=_DIGEST)
    provider: str = Field(min_length=1)
    request_model: str = Field(min_length=1)
    # Neither set means the physical send has no captured outcome (incomplete).
    response: CassetteResponse | None = None
    rejection: CassetteRejection | None = None
    # Why an outcome is absent: the send settled but no body was kept (over
    # 1 MiB, capture denied/failed), or the send never settled at all.
    gap: Literal["capture_missing", "unsettled"] | None = None
    # False when the request carried reasoning continuation whose original text
    # the cassette cannot reproduce (only reasoning digests are kept).
    replayable: bool = True
    # Case chain (multi-case replay_full): the dataset case key, and optionally the
    # repetition, this send was recorded for. Run-independent; None on single-chain
    # cassettes, whose serialized form (and digest) omits both keys.
    case_key: str | None = Field(default=None, min_length=1, max_length=255)
    repetition: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_outcome(self):
        if self.response is not None and self.rejection is not None:
            raise ValueError("cassette entry has both a response and a rejection")
        if self.gap is not None and (self.response is not None or self.rejection is not None):
            raise ValueError("cassette entry gap contradicts its outcome")
        return self

    @model_validator(mode="after")
    def _chain(self):
        if self.repetition is not None and self.case_key is None:
            raise ValueError("cassette entry repetition requires a case key")
        return self

    @model_serializer(mode="wrap")
    def _omit_unchained(self, handler):
        data = handler(self)
        for key in ("case_key", "repetition"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    @property
    def replayable_outcome(self) -> bool:
        return self.replayable and (self.response is not None or self.rejection is not None)


class ModelCassette(ImmutableModel):
    schema_version: Literal[1] = 1
    run_id: UUID
    entries: tuple[CassetteEntry, ...]

    @model_validator(mode="after")
    def _unique_ordinals(self):
        ordinals = [entry.ordinal for entry in self.entries]
        if len(set(ordinals)) != len(ordinals):
            raise ValueError("cassette ordinals must be unique")
        if any(entry.case_key is not None for entry in self.entries) and any(
            entry.case_key is None for entry in self.entries
        ):
            raise ValueError("cassette mixes case chains and unchained entries")
        return self

    @property
    def chained(self) -> bool:
        """One chain per dataset case (multi-case replay_full) instead of one source Run."""
        return any(entry.case_key is not None for entry in self.entries)

    def chain(self, case_key: str | None, repetition: int | None) -> tuple[CassetteEntry, ...]:
        """The entries one Run may replay: its case's chain, walked from that chain's start.

        Unchained cassettes are one chain (every entry). A chained cassette serves the
        exact (case, repetition) chain, else the case's repetition-free chain. An unknown
        case yields no entries; callers fail closed on that.
        """
        if not self.chained:
            return self.entries
        if case_key is None:
            return ()
        exact = tuple(
            e for e in self.entries if e.case_key == case_key and e.repetition == repetition
        )
        if exact or repetition is None:
            return exact
        return tuple(e for e in self.entries if e.case_key == case_key and e.repetition is None)

    @property
    def gap_count(self) -> int:
        return sum(1 for entry in self.entries if not entry.replayable_outcome)

    @property
    def complete(self) -> bool:
        """Replay refuses an incomplete cassette instead of falling back to a real send."""
        return bool(self.entries) and self.gap_count == 0


def cassette_digest(c: ModelCassette) -> str:
    return digest(c.model_dump(mode="json"))


class JudgeCassette(ModelCassette):
    """A Judge Run's cassette, usable only for the byte-identical subject output it scored.

    Judge replay (decision 5) also requires the judgement's context: the digest of
    the rubric, case input/reference, judge configuration and judge prompt version
    (``judge_context_digest``) and the dataset case it judged (``case_key``). Both
    are omitted when absent, so older cassettes keep their digest (and are never
    served by the gate).
    """

    subject_output_digest: str = Field(pattern=_DIGEST)
    judge_context_digest: str | None = Field(default=None, pattern=_DIGEST)
    case_key: str | None = Field(default=None, min_length=1, max_length=255)

    @model_serializer(mode="wrap")
    def _omit_unbound(self, handler):
        data = handler(self)
        for key in ("judge_context_digest", "case_key"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


def judge_subject_digest(subject) -> str:
    """Digest of the subject output exactly as the Judge received it in its materials."""
    return digest({"subject": subject})
