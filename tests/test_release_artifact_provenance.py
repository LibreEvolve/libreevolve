import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from libreevolve.tools.git_identity_capture import GitIdentityCaptureError
from libreevolve.tools.release_artifact_provenance import collect_release_artifact_provenance, main


class ReleaseProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        (self.root / 'pyproject.toml').write_text('[project]\nname="fixture"\n')
        (self.root / 'MANIFEST.in').write_text('fixture\n')
        dist = self.root / 'dist'
        dist.mkdir()
        (dist / 'fixture.whl').write_bytes(b'wheel')
        (dist / 'fixture.tar.gz').write_bytes(b'sdist')

    def test_real_entry_point_with_synthetic_repository(self):
        import subprocess
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        subprocess.run(['git', '-C', str(self.root), 'add', 'pyproject.toml'], check=True)
        subprocess.run(['git', '-C', str(self.root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture'], check=True)
        record = collect_release_artifact_provenance(self.root)
        self.assertEqual(len(record['source']['git_commit']), 40)
        self.assertFalse(record['source']['tracked_files_dirty'])
        (self.root / 'pyproject.toml').write_text('changed')
        self.assertTrue(collect_release_artifact_provenance(self.root)['source']['tracked_files_dirty'])

    def test_identity_and_status_fail_closed_at_cli(self):
        for target in ('capture_git_identity', '_tracked_status'):
            with self.subTest(target=target), patch('libreevolve.tools.release_artifact_provenance.' + target, side_effect=GitIdentityCaptureError('incomplete')):
                with patch('libreevolve.tools.release_artifact_provenance.capture_git_identity', return_value='a' * 40) if target == '_tracked_status' else unittest.mock.patch.dict({}, {}):
                    stderr = io.StringIO()
                    with redirect_stderr(stderr), self.assertRaises(SystemExit):
                        main(['--root', str(self.root)])
                    self.assertFalse((self.root / 'dist/release_artifact_provenance.json').exists())

if __name__ == '__main__':
    unittest.main()
