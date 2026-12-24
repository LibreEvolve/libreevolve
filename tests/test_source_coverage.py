import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CoverageTest(unittest.TestCase):
    def test_mixed_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = b"fictional bytes\n"
            (root / "source").write_bytes(data)
            candidate = {"title": "Fictional", "authors": ["A Example"], "doi": "10.1234/example", "edition": "1"}
            raw = json.dumps({"message": {"title": ["Fictional"], "author": [{"given": "A", "family": "Example"}], "DOI": candidate["doi"], "edition-number": "1"}}).encode()
            (root / "crossref").write_bytes(raw)
            rows = [{"id": "a", "kind": "bytes", "pin": {"id": "a", "edition": "1", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, "observation": {"id": "a", "edition": "1", "path": "source"}}, {"id": "b", "kind": "crossref", "candidate": candidate, "receipt": {"url": "https://api.crossref.org/works/10.1234/example", "sha256": hashlib.sha256(raw).hexdigest()}, "path": "crossref"}]
            def run(expected, records):
                (root / "expected.json").write_text(json.dumps(expected))
                (root / "records.json").write_text(json.dumps(records))
                p = subprocess.run([sys.executable, "-m", "libreevolve.source_coverage", str(root / "expected.json"), str(root / "records.json")], capture_output=True, text=True)
                return p.returncode, json.loads(p.stdout)
            self.assertEqual(run(["a", "b"], rows)[0], 0)
            self.assertEqual(run(["a", "b", "c"], rows)[1]["errors"], ["missing id: c"])
            self.assertNotEqual(run(["a"], rows)[0], 0)
            self.assertNotEqual(run(["a", "b"], rows + [rows[0]])[0], 0)
            for field in ("pin", "observation"):
                for invalid in (None, [], {"id": "wrong"}):
                    malformed = [dict(rows[0], **{field: invalid}), rows[1]]
                    code, report = run(["a", "b"], malformed)
                    self.assertNotEqual(code, 0)
                    self.assertFalse(report["ok"])
                    self.assertTrue(any("invalid audit: a:" in error for error in report["errors"]))
            (root / "source").write_bytes(b"tampered")
            self.assertNotEqual(run(["a", "b"], rows)[0], 0)
            (root / "source").write_bytes(data)
            rows[1]["candidate"]["edition"] = "2"
            self.assertNotEqual(run(["a", "b"], rows)[0], 0)
