"""Cross-check grouped fictional metadata against an independent reference map.

These tests exercise caller-side assertions only. The grouping contract does not
validate prompt or reward provenance and these strings are not actual artifacts.
"""

import unittest
import warnings

# Legacy fictional contract: deprecated on import, kept for backward compatibility (#307).
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from libreevolve.fictional_batch import Record, group_records


# Independent fictional expectations: item -> (parent, prompt, reward reference).
EXPECTED = {
    "item-a": ("parent-1", "prompt-1", "reward-a"),
    "item-b": ("parent-1", "prompt-1", "reward-b"),
    "item-c": ("parent-2", "prompt-2", "reward-c"),
    "item-d": ("parent-2", "prompt-2", "reward-d"),
}


def assert_references(batch, references):
    """Check exact membership and per-item references against a frozen oracle."""
    observed = {}
    for parent, records in batch.groups:
        for record in records:
            assert record.item_id not in observed
            assert record.parent_id == parent
            assert record.item_id in references
            observed[record.item_id] = (parent, *references[record.item_id])
    assert observed == EXPECTED
    assert set(references) == set(EXPECTED)


class ReferenceTests(unittest.TestCase):
    def test_grouped_metadata_matches_independent_references(self):
        records = [Record(parent, item, i) for i, (item, (parent, _, _)) in enumerate(EXPECTED.items())]
        references = {item: (prompt, reward) for item, (_, prompt, reward) in EXPECTED.items()}
        batch = group_records("fictional-snapshot", list(reversed(records)), {"parent-1": 2, "parent-2": 2})
        assert_references(batch, references)

    def test_rejects_misattribution(self):
        for fault in ("swapped-parent", "swapped-prompt", "swapped-reward", "missing", "extra"):
            with self.subTest(fault=fault):
                records = [Record(parent, item, i) for i, (item, (parent, _, _)) in enumerate(EXPECTED.items())]
                references = {item: (prompt, reward) for item, (_, prompt, reward) in EXPECTED.items()}
                if fault == "swapped-parent":
                    records[0] = Record("parent-2", "item-a", 0)
                    records[2] = Record("parent-1", "item-c", 2)
                elif fault == "swapped-prompt":
                    references["item-a"] = ("prompt-2", "reward-a")
                elif fault == "swapped-reward":
                    references["item-a"], references["item-c"] = ("prompt-1", "reward-c"), ("prompt-2", "reward-a")
                elif fault == "missing":
                    del references["item-a"]
                else:
                    references["extra"] = ("prompt-1", "reward-extra")
                batch = group_records("fictional-snapshot", records, {"parent-1": 2, "parent-2": 2})
                with self.assertRaises(AssertionError):
                    assert_references(batch, references)
