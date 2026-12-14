import json
import unittest
from libreevolve.checkpoint_metadata import CheckpointMetadata


def sample():
    return CheckpointMetadata(1, "tokenizer-fiction", "base-fiction", "policy-fiction", "optimizer-fiction", "rollout-fiction", "reward-fiction", "archive-fiction", "task-fiction", "evaluator-fiction")


class CheckpointMetadataTests(unittest.TestCase):
    def test_roundtrip_and_immutable(self):
        metadata = sample()
        self.assertEqual(CheckpointMetadata.from_json(metadata.to_json()), metadata)
        with self.assertRaises(AttributeError):
            metadata.policy = "changed"
        self.assertFalse(hasattr(metadata, "__dict__"))
        metadata.__init__(1, *(["changed"] * 9))
        self.assertEqual(metadata, sample())
        self.assertTrue(metadata.same_task(CheckpointMetadata.from_json(metadata.to_json())))

    def test_invalid_and_mismatched_identities(self):
        with self.assertRaises(TypeError):
            class MutableMetadata(CheckpointMetadata):
                pass
        class MutableString(str):
            pass
        with self.assertRaises(ValueError):
            CheckpointMetadata(1, MutableString("x"), *(["x"] * 8))
        data = json.loads(sample().to_json())
        for key, value in [("version", True), ("version", 2), ("policy", ""), ("task", None)]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                CheckpointMetadata.from_json(json.dumps(dict(data, **{key: value})))
        with self.assertRaises(ValueError):
            CheckpointMetadata.from_json(sample().to_json()[:-1] + ',"task":"other"}')
        data["evaluator"] = "other-fiction"
        self.assertFalse(sample().same_task(CheckpointMetadata.from_json(json.dumps(data))))
        data.pop("archive")
        with self.assertRaises(ValueError):
            CheckpointMetadata.from_json(json.dumps(data))
