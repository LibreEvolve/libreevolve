import unittest

from libreevolve.tools.ordered_archive_replay import Event, ReplayError, Snapshot, replay


class OrderedReplayTest(unittest.TestCase):
    def setUp(self):
        self.snapshots = {"a": Snapshot("a", 1), "b": Snapshot("b", 2),
                          "c": Snapshot("c", 0)}
        self.events = [Event(1, "admission", "a", "left", "inserted"),
                       Event(2, "migration", "a", "right", "inserted", "left"),
                       Event(3, "admission", "b", "left", "replaced"),
                       Event(4, "admission", "c", "left", "no_op"),
                       Event(5, "migration", "b", "right", "replaced", "left"),
                       Event(6, "migration", "b", "right", "no_op", "left")]
        self.expected = {"left": "b", "right": "b"}

    def test_interleaved_replacements_and_noops(self):
        result = replay(self.events, self.snapshots, self.expected)
        self.assertEqual(result, self.expected)
        self.assertIsNot(result, self.expected)

    def test_missing_snapshot_and_altered_or_reordered_evidence(self):
        cases = [(self.events, {"a": self.snapshots["a"]}, self.expected),
                 ([self.events[1], self.events[0]], self.snapshots, self.expected),
                 (self.events[:2] + [Event(3, "admission", "b", "left", "no_op")], self.snapshots, self.expected),
                 (self.events, self.snapshots, {"left": "a"}),
                 ([Event(1, "migration", "a", "left", "inserted", "right")], self.snapshots, {})]
        for events, snapshots, expected in cases:
            with self.subTest(events=events):
                before = dict(expected)
                with self.assertRaises(ReplayError):
                    replay(events, snapshots, expected)
                self.assertEqual(expected, before)

    def test_empty_archive_and_bad_score(self):
        self.assertEqual(replay([], {}, {}), {})
        with self.assertRaisesRegex(ReplayError, "invalid score"):
            replay([Event(1, "admission", "x", "cell", "inserted")],
                   {"x": Snapshot("x", float("nan"))}, {})


if __name__ == "__main__":
    unittest.main()
