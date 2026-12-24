import random
import warnings

import pytest

# Legacy fictional contract: deprecated on import, kept for backward compatibility (#307).
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from libreevolve.fictional_batch import Record, group_records


def test_deterministic_grouping_and_snapshot():
    records = [Record(f"p{i:02}", f"x{i:02}-{j:02}", j) for i in range(32) for j in range(16)]
    expected = group_records("snapshot-1", records, {f"p{i:02}": 16 for i in range(32)})
    random.Random(17).shuffle(records)
    assert group_records("snapshot-1", records, {f"p{i:02}": 16 for i in reversed(range(32))}) == expected
    assert expected.snapshot_id == "snapshot-1"
    assert sum(len(group) for _, group in expected.groups) == 512


def test_ties_and_empty_batch():
    result = group_records("s", [Record("b", "z", 0), Record("b", "a", 0), Record("a", "c", 1)], {"b": 2, "a": 1})
    assert [(p, [r.item_id for r in rs]) for p, rs in result.groups] == [("a", ["c"]), ("b", ["a", "z"])]
    assert group_records("s", [], {}).groups == ()


@pytest.mark.parametrize("snapshot,records,counts", [
    (" ", [], {}), ("s", [], {"a": 1}), ("s", [Record("a", "x", 0)], {}),
    ("s", [Record("a", "x", 0), Record("b", "x", 1)], {"a": 1, "b": 1}),
    ("s", [Record("a", "x", True)], {"a": 1}), ("s", [Record("a", "x", -1)], {"a": 1}),
    ("s", [Record("a", "x", 0)], {"a": True}), ("s", [], {"a": 0}),
])
def test_rejects_invalid_metadata(snapshot, records, counts):
    with pytest.raises((TypeError, ValueError)):
        group_records(snapshot, records, counts)
