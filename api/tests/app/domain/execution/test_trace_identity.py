import re
from uuid import UUID

import pytest

from app.domain.execution.trace_identity import (
    parse_traceparent,
    span_id_for,
    trace_id_for,
    traceparent,
)

RUN = UUID("11111111-1111-1111-1111-111111111111")


def test_ids_are_deterministic_and_well_formed():
    assert trace_id_for(RUN) == trace_id_for(RUN)
    assert re.fullmatch(r"[0-9a-f]{32}", trace_id_for(RUN))
    assert span_id_for("run", str(RUN)) != span_id_for("activity", str(RUN))
    assert re.fullmatch(r"[0-9a-f]{16}", span_id_for("invocation", "inv-1"))


def test_traceparent_roundtrip():
    tp = traceparent(trace_id_for(RUN), span_id_for("run", str(RUN)))
    assert tp.startswith("00-")
    assert tp.endswith("-01")
    assert parse_traceparent(tp) == (trace_id_for(RUN), span_id_for("run", str(RUN)))


def test_zero_ids_rejected():
    with pytest.raises(ValueError, match="trace_id"):
        traceparent("0" * 32, span_id_for("run", "x"))
    with pytest.raises(ValueError, match="span_id"):
        traceparent(trace_id_for(RUN), "0" * 16)
    with pytest.raises(ValueError, match="trace_id"):
        parse_traceparent(f"00-{'0' * 32}-{'1' * 16}-01")


@pytest.mark.parametrize(
    "bad", ["", "garbage", "00-abc-def-01", "00-" + "g" * 32 + "-" + "1" * 16 + "-01"]
)
def test_malformed_traceparent_rejected(bad):
    with pytest.raises(ValueError, match="malformed"):
        parse_traceparent(bad)
