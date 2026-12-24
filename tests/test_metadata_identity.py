import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class MetadataIdentityTest(unittest.TestCase):
    def test_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = {"title": "Fictional Study", "authors": ["A Example", "B Example"], "doi": "10.1234/fiction", "edition": "1"}
            record = {"message": {"title": [candidate["title"]], "author": [{"given": "A", "family": "Example"}, {"given": "B", "family": "Example"}], "DOI": candidate["doi"], "edition-number": "1"}}
            raw = json.dumps(record).encode()
            receipt = {"url": "https://api.crossref.org/works/10.1234/fiction", "sha256": hashlib.sha256(raw).hexdigest()}
            def run(c=candidate, r=receipt, b=raw):
                (root / "candidate.json").write_text(json.dumps(c))
                (root / "receipt.json").write_text(json.dumps(r))
                (root / "record.json").write_bytes(b)
                result = subprocess.run([sys.executable, "-m", "libreevolve.metadata_identity", str(root / "candidate.json"), str(root / "receipt.json"), str(root / "record.json")], capture_output=True, text=True)
                return result.returncode, json.loads(result.stdout)
            self.assertEqual(run()[0], 0)
            for field, value in (("title", "Other"), ("authors", list(reversed(candidate["authors"]))), ("edition", "2")):
                self.assertEqual(run(dict(candidate, **{field: value}))[0], 1)
            self.assertEqual(run(dict(candidate, doi="10.1234/other"))[0], 1)
            version_only = {"message": dict(record["message"])}
            del version_only["message"]["edition-number"]
            version_only["message"]["version"] = "1"
            version_raw = json.dumps(version_only).encode()
            self.assertEqual(run(r=dict(receipt, sha256=hashlib.sha256(version_raw).hexdigest()), b=version_raw)[0], 1)
            self.assertEqual(run(b=raw + b" ")[0], 1)
            self.assertEqual(run(r=dict(receipt, url="https://example.org/record"))[0], 1)
            duplicate = b'{"message":{},"message":{}}'
            self.assertEqual(run(r=dict(receipt, sha256=hashlib.sha256(duplicate).hexdigest()), b=duplicate)[0], 1)


if __name__ == "__main__":
    unittest.main()
