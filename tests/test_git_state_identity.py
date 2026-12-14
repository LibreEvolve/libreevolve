"""Exercise runtime provenance against a small local Git fixture."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from libreevolve.core.provenance import git_state
from libreevolve.tools.git_identity_capture import GitIdentityCaptureError


class GitStateIdentityTests(unittest.TestCase):
    def test_complete_local_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git("init", "-q")
            (root / "fixture.txt").write_text("fixture\n")
            git("add", "fixture.txt")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "fixture")
            expected = git("rev-parse", "HEAD").stdout.decode().strip()
            state = git_state(root)
            self.assertTrue(state["available"])
            self.assertEqual(state["head"], expected)
            self.assertFalse(state["dirty"])

    def test_incomplete_head_is_not_disclosed(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            with patch("libreevolve.core.provenance.capture_git_identity",
                       side_effect=GitIdentityCaptureError("fictional raw output")):
                state = git_state(Path(directory))
            self.assertTrue(state["available"])
            self.assertIsNone(state["head"])
            self.assertNotIn("fictional raw output", repr(state))
