import json
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from libreevolve.task_metadata import ModelIdentity, ModelRole, ResetReceipt, TaskIdentity


class TaskMetadataTest(unittest.TestCase):
    def test_fictional_fixture(self):
        data = json.loads((Path(__file__).parent / "fixtures/task_metadata/example.json").read_text())
        task = TaskIdentity(**data["task"])
        receipt = ResetReceipt(task=task, **data["reset"])
        models = [ModelIdentity(role=ModelRole(m["role"]), model_id=m["model_id"], version=m["version"]) for m in data["models"]]
        self.assertEqual(receipt.task, task)
        self.assertEqual([m.role for m in models], [ModelRole.RUN_MODEL, ModelRole.AUTHORING_UTILITY])
        with self.assertRaises(FrozenInstanceError):
            receipt.seed = 8

    def test_invalid_declarations(self):
        for seed in (-1, True, 1.5, "7"):
            with self.subTest(seed=seed), self.assertRaises(ValueError):
                ResetReceipt(TaskIdentity("task", "1"), "receipt", seed)
        for construct in (
            lambda: TaskIdentity("", "1"),
            lambda: TaskIdentity("task", " "),
            lambda: ModelIdentity("run_model", "model", "1"),
            lambda: ModelIdentity(ModelRole.RUN_MODEL, "model", ""),
            lambda: ResetReceipt("task", "receipt", 0),
            lambda: ResetReceipt(TaskIdentity("task", "1"), " receipt", 0),
        ):
            with self.assertRaises(ValueError):
                construct()


if __name__ == "__main__":
    unittest.main()
