from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.evaluation.cassette import (
    CassetteEntry,
    CassetteRejection,
    CassetteResponse,
    ModelCassette,
    cassette_digest,
)


def _entry(ordinal=0, **outcome):
    return CassetteEntry(
        ordinal=ordinal,
        logical_identity="model:0",
        attempt=0,
        fallback_ordinal=ordinal,
        native_payload_digest="a" * 64,
        provider="openai",
        request_model="m",
        **outcome,
    )


def test_cassette_digest_is_content_addressed_and_order_sensitive():
    run_id = uuid4()
    rejected = _entry(0, rejection=CassetteRejection(status=429, code="rate_limit_exceeded"))
    answered = _entry(1, response=CassetteResponse(content="hi", finish_reason="stop"))
    first = ModelCassette(run_id=run_id, entries=(rejected, answered))
    again = ModelCassette.model_validate(first.model_dump(mode="json"))
    assert cassette_digest(first) == cassette_digest(again)
    assert len(cassette_digest(first)) == 64
    swapped = ModelCassette(run_id=run_id, entries=(answered, rejected))
    assert cassette_digest(swapped) != cassette_digest(first)


def test_entry_rejects_two_outcomes_and_duplicate_ordinals():
    with pytest.raises(ValidationError):
        _entry(
            response=CassetteResponse(content="x"),
            rejection=CassetteRejection(status=400, code="bad"),
        )
    with pytest.raises(ValidationError):
        ModelCassette(run_id=uuid4(), entries=(_entry(0), _entry(0)))
    with pytest.raises(ValidationError):
        CassetteResponse(reasoning_ref="not-a-digest")
