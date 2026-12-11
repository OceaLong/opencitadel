"""Deterministic test sharding for CI (`pytest --shard i/n`, 1-based).

Each shard runs against its own PostgreSQL/Redis services. Test files are the
unit of distribution so module-level fixtures and import side effects stay
together; a file whose recorded duration exceeds half the per-shard budget is
split per test. Weights come from `tests/shard_durations.json`, the per-file
wall time recorded from CI (unknown files get the median). Refresh it when the
shards drift apart.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

import pytest

_DURATIONS = Path(__file__).with_name("shard_durations.json")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        help="Run only shard I of N (format I/N, 1-based) of the collected tests.",
    )


def _parse(spec: str) -> tuple[int, int]:
    index, _, total = spec.partition("/")
    shard, count = int(index), int(total)
    if count < 1 or not 1 <= shard <= count:
        raise pytest.UsageError(f"--shard expects I/N with 1 <= I <= N, got {spec!r}")
    return shard, count


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = config.getoption("--shard")
    if not spec:
        return
    shard, count = _parse(spec)
    recorded: dict[str, float] = json.loads(_DURATIONS.read_text(encoding="utf-8"))
    default = statistics.median(recorded.values()) if recorded else 1.0

    by_file: dict[str, list[pytest.Item]] = defaultdict(list)
    for item in items:
        by_file[item.nodeid.split("::", 1)[0]].append(item)

    total = sum(recorded.get(path, default) for path in by_file)
    split_above = total / count / 2
    units: list[tuple[float, str, list[pytest.Item]]] = []
    for path, members in by_file.items():
        weight = recorded.get(path, default)
        if weight > split_above and len(members) > 1:
            share = weight / len(members)
            # Position, not node id: parametrize ids may embed random values.
            units.extend(
                (share, f"{path}::{position:06d}", [member])
                for position, member in enumerate(members)
            )
        else:
            units.append((weight, path, members))

    # Longest-processing-time greedy assignment; ties broken by a stable key so
    # the partition is identical on every shard.
    loads = [0.0] * count
    selected: set[int] = set()
    for weight, _key, members in sorted(units, key=lambda unit: (-unit[0], unit[1])):
        target = min(range(count), key=lambda index: (loads[index], index))
        loads[target] += weight
        if target == shard - 1:
            selected.update(id(member) for member in members)

    keep = [item for item in items if id(item) in selected]
    drop = [item for item in items if id(item) not in selected]
    items[:] = keep
    if drop:
        config.hook.pytest_deselected(items=drop)
