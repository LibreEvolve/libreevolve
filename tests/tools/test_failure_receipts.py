import unittest

from libreevolve.tools.failure_receipts import FailureReceipt, filter_failure_receipts


class FailureReceiptTests(unittest.TestCase):
    def test_expiry_capacity_and_deterministic_ties(self):
        receipts = [FailureReceipt(4, 3, 10), FailureReceipt(3, 5, 11),
                    FailureReceipt(2, 5, 12), FailureReceipt(1, 2, 9)]
        expected = (receipts[2], receipts[1])
        self.assertEqual(filter_failure_receipts(receipts, now=10, limit=2), expected)
        self.assertEqual(filter_failure_receipts(reversed(receipts), now=10, limit=2), expected)
        self.assertEqual(filter_failure_receipts(receipts, now=10, limit=4), expected)
        self.assertEqual(filter_failure_receipts(receipts, now=10, limit=0), ())

    def test_duplicate_rejected_even_if_expired_or_beyond_limit(self):
        receipts = [FailureReceipt(1, 1, 2), FailureReceipt(1, 3, 8)]
        with self.assertRaises(ValueError):
            filter_failure_receipts(receipts, now=4, limit=0)

    def test_invalid_input_is_rejected(self):
        for receipts, now, limit in [([FailureReceipt(1, 2, 2)], 2, 1),
                                     ([FailureReceipt(1, 3, 5)], 2, 1),
                                     ([FailureReceipt(True, 1, 3)], 2, 1),
                                     ([FailureReceipt(1, 1, 3)], 2, -1),
                                     ([FailureReceipt(1, 1, 3)], True, 1)]:
            with self.subTest(receipts=receipts, now=now, limit=limit):
                with self.assertRaises(ValueError):
                    filter_failure_receipts(receipts, now=now, limit=limit)


if __name__ == '__main__':
    unittest.main()
