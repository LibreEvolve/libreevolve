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


if __name__ == "__main__":
    unittest.main()
