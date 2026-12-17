import copy
import json
import subprocess
import sys
import unittest

from libreevolve.dossier_handoff import ValidationError, validate


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.doc = {"version": 1, "handoffs": [
            {"id": "a", "dossier_id": "paper-a", "receipt": {"id": "r-a", "recipient": "reader"}},
            {"id": "b", "dossier_id": "paper-b", "receipt": {"id": "r-b", "recipient": "reader"}},
        ]}

    def test_valid(self):
        self.assertIsNone(validate(self.doc))

    def test_duplicate_ids_and_missing_receipts(self):
        for key in ("id", "dossier_id"):
            document = copy.deepcopy(self.doc)
            document["handoffs"][1][key] = document["handoffs"][0][key]
            with self.subTest(key=key), self.assertRaises(ValidationError):
                validate(document)
        document = copy.deepcopy(self.doc)
        document["handoffs"][1]["receipt"]["id"] = "r-a"
        with self.assertRaises(ValidationError):
            validate(document)
        for receipt in (None, {}, {"id": "r"}):
            document = copy.deepcopy(self.doc)
            document["handoffs"][0]["receipt"] = receipt
            with self.subTest(receipt=receipt), self.assertRaises(ValidationError):
                validate(document)

    def test_invalid_shapes(self):
        for document in ({"version": True, "handoffs": []}, {"version": 1, "handoffs": []},
                         {"version": 1, "handoffs": [None]}, {"version": 1, "handoffs": [], "extra": 1}):
            with self.subTest(document=document), self.assertRaises(ValidationError):
                validate(document)

    def test_cli(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            for content, expected in ((json.dumps(self.doc), 0),
                ('{"version":1,"version":1,"handoffs":[]}', 1),
                ('{"version":1,"handoffs": [', 1)):
                path.write_text(content, encoding="utf-8")
                result = subprocess.run([sys.executable, "-m", "libreevolve.dossier_handoff", str(path)], capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
