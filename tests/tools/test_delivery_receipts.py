import itertools
import unittest

from libreevolve.tools.delivery_receipts import Receipt, RecoveryState, reduce_receipts


class DeliveryReceiptsTest(unittest.TestCase):
    def test_replay_and_reordering_are_idempotent(self):
        a = Receipt("one", "fictional-a", 3)
        b = Receipt("two", "fictional-b", 5)
        expected = RecoveryState((("one", "fictional-a"), ("two", "fictional-b")), 8)
        for delivery in itertools.permutations((a, b, a)):
            self.assertEqual(reduce_receipts(delivery), expected)
        self.assertEqual(reduce_receipts([]), RecoveryState((), 0))

    def test_conflicts_rejected_in_both_orders(self):
        original = Receipt("one", "fictional-a", 3)
        for conflict in (Receipt("one", "fictional-b", 3), Receipt("one", "fictional-a", 4)):
            for delivery in ((original, conflict), (conflict, original)):
                with self.assertRaisesRegex(ValueError, "conflicting receipt ID"):
                    reduce_receipts(delivery)

    def test_invalid_receipts_rejected(self):
        for receipt in (Receipt("", "a", 1), Receipt("a", "", 1),
                        Receipt("a", "b", -1), Receipt("a", "b", True),
                        Receipt("a", "b", 1.5), None):
            with self.assertRaises(ValueError):
                reduce_receipts([receipt])


if __name__ == "__main__":
    unittest.main()
