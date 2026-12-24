import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROFILE = Path(__file__).parent / "fixtures/offline_profiles/local.json"


def run(path, digest):
    return subprocess.run([sys.executable, "-m", "libreevolve.offline_profile_lint", str(path), "--sha256", digest], capture_output=True, text=True)


class ProfileLintTest(unittest.TestCase):
    def test_entry_point_accepts_identified_profile(self):
        digest = hashlib.sha256(PROFILE.read_bytes()).hexdigest()
        result = run(PROFILE, digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(digest, result.stdout)

    def test_rejects_tampering_and_unsupported_settings(self):
        original = PROFILE.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_bytes(original + b" ")
            self.assertNotEqual(run(path, digest).returncode, 0)
            for content in (original.replace(b"fictional-local", b"distributed"), original.replace(b"no-execution", b"privileged"), b'{"format":"fictional-profile-v1","format":"fictional-profile-v1","host":"fictional-local","security":"no-execution"}'):
                path.write_bytes(content)
                self.assertNotEqual(run(path, hashlib.sha256(content).hexdigest()).returncode, 0)


if __name__ == "__main__":
    unittest.main()
