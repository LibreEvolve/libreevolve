import unittest
from dataclasses import replace

from libreevolve.checkpoint_comparison import Declaration, mismatches
from libreevolve.checkpoint_metadata import CheckpointMetadata


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        checkpoint = CheckpointMetadata(1, *[f"fiction-{i}" for i in range(9)])
        self.left = Declaration(checkpoint, "base", 7, 10, "fictional-steps")
        self.right = Declaration(checkpoint._replace(policy="fiction-other"), "dynamic-rl", 7, 10, "fictional-steps")

    def test_aligned_different_baselines(self):
        self.assertEqual(mismatches(self.left, self.right), ())

    def test_each_control_and_order(self):
        for field in ("task", "evaluator", "base", "tokenizer"):
            with self.subTest(field=field):
                changed = replace(self.right, checkpoint=self.right.checkpoint._replace(**{field: "different"}))
                self.assertEqual(mismatches(self.left, changed), (field,))
        changed = replace(self.right, seed=8, budget=11, budget_unit="other")
        self.assertEqual(mismatches(self.left, changed), ("seed", "budget", "budget_unit"))

    def test_rejects_invalid_declarations(self):
        for field, value in (("baseline", "unknown"), ("seed", True), ("seed", -1), ("budget", 0), ("budget", True), ("budget_unit", " "), ("checkpoint", None)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(self.left, **{field: value})
        with self.assertRaises(TypeError):
            mismatches(self.left, None)


if __name__ == "__main__":
    unittest.main()
