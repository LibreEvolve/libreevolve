import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from libreevolve.tools.git_identity_capture import GitIdentityCaptureError, _capture, capture_git_identity
from libreevolve.tools.git_identity_contract import IncompleteGitIdentity, parse_git_identity


class CaptureTests(unittest.TestCase):
    def fake(self, code):
        return subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=(os.name == 'posix'))

    def test_flood_both_streams_and_reject_valid_prefix(self):
        p = self.fake("import sys; sys.stdout.buffer.write(b'a'*40+b'x'*100000); sys.stderr.buffer.write(b'z'*100000)")
        with self.assertRaisesRegex(GitIdentityCaptureError, 'incomplete or oversized'):
            _capture(p, limit=40, timeout=5)
        self.assertIsNotNone(p.poll())
        with self.assertRaises(IncompleteGitIdentity):
            parse_git_identity(b'a' * 40, complete=False)

    def test_timeout_reaps_child(self):
        p = self.fake('import time; time.sleep(30)')
        with self.assertRaisesRegex(GitIdentityCaptureError, 'timed out'):
            _capture(p, limit=128, timeout=0.2)
        self.assertIsNotNone(p.poll())

    def test_failure_does_not_disclose_output(self):
        p = self.fake("import sys; sys.stderr.write('private-output'); sys.exit(3)")
        with self.assertRaises(GitIdentityCaptureError) as caught:
            _capture(p, limit=128, timeout=5)
        self.assertNotIn('private-output', str(caught.exception))

    def test_real_local_git_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.run(['git', *args], cwd=directory, check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git('init', '-q')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.invalid')
            Path(directory, 'file').write_text('benign\n')
            git('add', 'file')
            git('commit', '-qm', 'initial')
            expected = git('rev-parse', 'HEAD').stdout.decode().strip()
            self.assertEqual(capture_git_identity(directory), expected)
            with self.assertRaises(GitIdentityCaptureError):
                capture_git_identity(directory, max_bytes=40)
