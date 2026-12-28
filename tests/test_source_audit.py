import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def run(tmp_path, pins, inventory):
    (tmp_path / "pins.json").write_text(json.dumps(pins))
    (tmp_path / "inventory.json").write_text(json.dumps(inventory))
    result = subprocess.run([sys.executable, "-m", "libreevolve.source_audit", str(tmp_path / "pins.json"), str(tmp_path / "inventory.json")], capture_output=True, text=True)
    return result.returncode, json.loads(result.stdout)


def exercise_entrypoint(tmp_path):
    data = b"fictional source alpha\n"
    (tmp_path / "alpha.txt").write_bytes(data)
    pin = {"id": "fictional-alpha", "edition": "1", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    item = {"id": "fictional-alpha", "edition": "1", "path": "alpha.txt"}
    code, report = run(tmp_path, [pin], [item])
    assert code == 0 and report == {"ok": True, "count": 1, "sources": [pin], "errors": []}
    assert run(tmp_path, [pin, pin], [item])[0] == 1
    assert run(tmp_path, [pin], [dict(item, edition="2")])[1]["errors"] == ["edition mismatch: fictional-alpha"]
    (tmp_path / "alpha.txt").write_bytes(b"fictional source alphb\n")
    assert run(tmp_path, [pin], [item])[1]["errors"] == ["sha256 mismatch: fictional-alpha"]
    assert run(tmp_path, [pin], [])[1]["errors"] == ["missing id: fictional-alpha"]
    assert run(tmp_path, [], [item])[0] == 1


class SourceAuditTest(unittest.TestCase):
    def test_offline_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            exercise_entrypoint(Path(directory))


class ExpectedCountTest(unittest.TestCase):
    def test_fifty_three_sources_and_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pins, inventory = [], []
            for number in range(53):
                ident = f"fictional-{number:02d}"
                data = f"fictional bytes {number:02d}\n".encode()
                (base / ident).write_bytes(data)
                pins.append({"id": ident, "edition": "1", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
                inventory.append({"id": ident, "edition": "1", "path": ident})

            def invoke(declared, observed, *options):
                (base / "pins.json").write_text(json.dumps(declared))
                (base / "inventory.json").write_text(json.dumps(observed))
                result = subprocess.run([sys.executable, "-m", "libreevolve.source_audit", *options, str(base / "pins.json"), str(base / "inventory.json")], capture_output=True, text=True)
                return result.returncode, result.stdout, json.loads(result.stdout)

            code, output, report = invoke(pins[::-1], inventory[::2] + inventory[1::2], "--expected-count", "53")
            self.assertEqual(code, 0)
            self.assertEqual(report, {"ok": True, "count": 53, "sources": pins, "errors": []})
            self.assertEqual(output, invoke(pins, inventory[::-1], "--expected-count", "53")[1])
            code, _, report = invoke(pins[:-1], inventory[:-1], "--expected-count", "53")
            self.assertEqual(code, 1)
            self.assertEqual(report["count"], 52)
            self.assertFalse(report["ok"])
            self.assertTrue(any("count" in error for error in report["errors"]))
            self.assertEqual(invoke(pins[:-1], inventory[:-1])[0], 0)
            code, _, report = invoke(pins, inventory + [inventory[0]], "--expected-count", "53")
            self.assertEqual(code, 1)
            self.assertIn("duplicate inventory id", report["errors"][0])
            changed = list(inventory)
            changed[0] = dict(changed[0], edition="2")
            code, _, report = invoke(pins, changed, "--expected-count", "53")
            self.assertEqual(code, 1)
            self.assertEqual(report["errors"], ["edition mismatch: fictional-00"])
            (base / "fictional-00").write_bytes(b"fictional bytes XX\n")
            code, _, report = invoke(pins, inventory, "--expected-count", "53")
            self.assertEqual(code, 1)
            self.assertEqual(report["errors"], ["sha256 mismatch: fictional-00"])

    def test_invalid_expected_count(self):
        for count in ("0", "-1", "not-a-number"):
            result = subprocess.run([sys.executable, "-m", "libreevolve.source_audit", "--expected-count", count, "pins.json", "inventory.json"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("expected count must be a positive integer", result.stderr)


if __name__ == "__main__":
    unittest.main()
