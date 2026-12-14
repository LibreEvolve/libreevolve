import unittest

from gate import decide


class FeedbackGateTests(unittest.TestCase):
    def test_all_fictional_combinations(self):
        from itertools import product
        for specific, supported, actionable, contradictory in product((False, True), repeat=4):
            record = dict(specific=specific, supported=supported,
                          actionable=actionable, contradictory=contradictory)
            expected = "accept" if (specific, supported, actionable, contradictory) == (True, True, True, False) else "discard"
            with self.subTest(record=record):
                self.assertEqual(decide(record), expected)

    def test_malformed_records_fail_closed(self):
        valid = dict(specific=True, supported=True, actionable=True, contradictory=False)
        for bad in ({}, {**valid, "score": 1}, {**valid, "specific": 1}, None):
            with self.subTest(record=bad), self.assertRaises(ValueError):
                decide(bad)


if __name__ == "__main__":
    unittest.main()
