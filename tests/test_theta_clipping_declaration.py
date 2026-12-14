"""Check a fictional named pair, not a training or clipping implementation."""

import json
from pathlib import Path
import unittest


FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "docs/research/2511-23473-clipping/fictional.json"
)
EXPECTED = {"clip_low": "0.11", "clip_high": "0.31"}


class FictionalDeclarationTest(unittest.TestCase):
    def test_named_pair_and_swapped_labels(self):
        pair = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(pair, EXPECTED)
        self.assertNotEqual(
            {"clip_low": pair["clip_high"], "clip_high": pair["clip_low"]}, EXPECTED
        )
        self.assertNotEqual({"clip_low": pair["clip_low"]}, EXPECTED)
