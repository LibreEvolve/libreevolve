import unittest

from libreevolve.core.queue_state import Claim, QueueState


class QueueStateTests(unittest.TestCase):
    def test_capacity_fifo_and_release(self):
        state = QueueState(2).enqueue("a").enqueue("b")
        with self.assertRaises(ValueError):
            state.enqueue("c")
        state, first = state.claim()
        self.assertEqual(first.item, "a")
        with self.assertRaises(ValueError):
            state.enqueue("c")  # claimed entries still consume capacity
        state = state.finish(first, requeue=True)
        state, second = state.claim()
        self.assertEqual(second.item, "b")
        state = state.finish(second)
        state, replacement = state.claim()
        self.assertEqual(replacement.item, "a")
        self.assertGreater(replacement.receipt, first.receipt)
        with self.assertRaises(ValueError):
            state.finish(first)
        self.assertEqual(state.finish(replacement).waiting, ())

    def test_replay_and_tampering(self):
        initial = QueueState(1).enqueue("a")
        self.assertEqual(initial.claim(), initial.claim())
        state, receipt = initial.claim()
        for bad in (Claim("a", receipt.receipt + 1), Claim("b", receipt.receipt), Claim("a", True), receipt.receipt):
            with self.assertRaises(ValueError):
                state.finish(bad)
        with self.assertRaises(ValueError):
            state.enqueue("a")
        done = state.finish(receipt)
        with self.assertRaises(ValueError):
            done.finish(receipt)
        newer, new_receipt = done.enqueue("a").claim()
        with self.assertRaises(ValueError):
            newer.finish(receipt)
        self.assertNotEqual(receipt, new_receipt)

    def test_invalid_states(self):
        for make in (lambda: QueueState(True), lambda: QueueState(1, ("a", "a")),
                     lambda: QueueState(1, (), (Claim("a", 1),), 1),
                     lambda: QueueState(1).enqueue(" "), lambda: QueueState(1).claim()):
            with self.assertRaises(ValueError):
                make()


if __name__ == "__main__":
    unittest.main()
