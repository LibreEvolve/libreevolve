import dataclasses
import unittest

from libreevolve.seed_receipt import ExpectedSeed, ReceiptResult, validate_receipt


class SeedReceiptTests(unittest.TestCase):
    def setUp(self):
        self.expected = ExpectedSeed("fictional-seed-v1", "fictional-check-v1")

    def test_valid_declaration(self):
        self.assertEqual(validate_receipt(self.expected, "fictional-seed-v1", "fictional-check-v1", "valid"), ReceiptResult.ACCEPTED)

    def test_missing_and_mismatched_identifiers_have_distinct_results(self):
        for seed, evaluator in [("", "fictional-check-v1"), ("fictional-seed-v1", None), (" ", "fictional-check-v1")]:
            self.assertEqual(validate_receipt(self.expected, seed, evaluator, "valid"), ReceiptResult.MISSING_IDENTITY)
        for seed, evaluator in [("other", "fictional-check-v1"), ("fictional-seed-v1", "other")]:
            self.assertEqual(validate_receipt(self.expected, seed, evaluator, "valid"), ReceiptResult.IDENTITY_MISMATCH)

    def test_status_fails_closed(self):
        for status in ("invalid", "unknown", "", None, True):
            self.assertEqual(validate_receipt(self.expected, "fictional-seed-v1", "fictional-check-v1", status), ReceiptResult.NOT_VALIDATED)

    def test_expected_identifiers_are_required_and_immutable(self):
        with self.assertRaises(ValueError):
            ExpectedSeed("", "fictional-check-v1")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            self.expected.seed_id = "other"
        self.assertFalse(hasattr(self.expected, "__dict__"))


if __name__ == "__main__":
    unittest.main()
