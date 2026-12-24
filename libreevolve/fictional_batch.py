"""Deterministic grouping of fictional metadata; no generation or evaluation.

.. deprecated::
    Legacy engineering-preview module. It groups caller-supplied fictional
    records and proves nothing about a run: it generates, samples and
    evaluates nothing. No runtime module (loop, database, evaluator, CLI)
    imports it; ``tests/test_no_inert_runtime_stubs.py`` enforces that.
    It stays importable for backward compatibility and emits a
    ``DeprecationWarning`` on first import.

    Real replacements: candidate and history records frozen by the
    cross-tier contracts (``libreevolve.history.program.v1`` and others, see
    ``docs/adr/alphaevolve_data_contracts.md``) and the ordered admission
    events in ``archive_events.jsonl`` written by
    ``libreevolve.core.database``.
"""

import warnings
from collections import Counter
from dataclasses import dataclass

warnings.warn(
    "libreevolve.fictional_batch is deprecated legacy engineering-preview code: "
    "it groups caller-supplied fictional records and executes nothing. Use the "
    "frozen cross-tier records (docs/adr/alphaevolve_data_contracts.md) and the "
    "archive events written by libreevolve.core.database instead.",
    DeprecationWarning,
    stacklevel=2,
)


@dataclass(frozen=True)
class Record:
    parent_id: str
    item_id: str
    order: int


@dataclass(frozen=True)
class Batch:
    snapshot_id: str
    groups: tuple[tuple[str, tuple[Record, ...]], ...]


def group_records(snapshot_id: str, records: list[Record], counts: dict[str, int]) -> Batch:
    """Group by sorted parent ID, then numeric order and item ID (contract v1).

    The caller supplies an opaque snapshot ID and exact expected per-parent counts.
    Empty batches are valid only with an empty counts mapping. IDs are nonempty
    strings; item IDs are globally unique, and order values are nonnegative ints.
    """
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise ValueError("snapshot_id must be a nonempty string")
    if not isinstance(records, list) or not isinstance(counts, dict):
        raise TypeError("records must be a list and counts a dict")
    for parent, count in counts.items():
        if not isinstance(parent, str) or not parent.strip():
            raise ValueError("parent IDs must be nonempty strings")
        if type(count) is not int or count <= 0:
            raise ValueError("expected counts must be positive integers")
    seen = set()
    actual = Counter()
    grouped = {parent: [] for parent in counts}
    for record in records:
        if not isinstance(record, Record):
            raise TypeError("records must contain Record instances")
        if any(not isinstance(value, str) or not value.strip() for value in (record.parent_id, record.item_id)):
            raise ValueError("record IDs must be nonempty strings")
        if type(record.order) is not int or record.order < 0:
            raise ValueError("order must be a nonnegative integer")
        if record.item_id in seen:
            raise ValueError("item IDs must be globally unique")
        if record.parent_id not in grouped:
            raise ValueError("unexpected parent")
        seen.add(record.item_id)
        actual[record.parent_id] += 1
        grouped[record.parent_id].append(record)
    if dict(actual) != counts:
        raise ValueError("per-parent counts do not match")
    return Batch(snapshot_id, tuple(
        (parent, tuple(sorted(grouped[parent], key=lambda r: (r.order, r.item_id))))
        for parent in sorted(grouped)
    ))
