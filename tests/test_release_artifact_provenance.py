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
        expected = subprocess.check_output(['git', '-C', str(self.root), 'rev-parse', 'HEAD'], text=True).strip()
        self.assertEqual(record['source']['git_commit'], expected)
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


class RestoredReleaseCoverage(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / 'pyproject.toml').write_text('[project]\nname="fixture"\n')
        (self.root / 'MANIFEST.in').write_text('fixture\n')
        workflow = self.root / '.github/workflows'
        workflow.mkdir(parents=True)
        (workflow / 'tests.yml').write_text('name: Tests\n')
        self.dist = self.root / 'dist'
        self.dist.mkdir()
        self.identity = self.enterContext(patch(
            'libreevolve.tools.release_artifact_provenance.capture_git_identity', return_value='a' * 40))
        from libreevolve.tools.release_artifact_provenance import _tracked_status
        self.real_status = _tracked_status
        self.status = self.enterContext(patch(
            'libreevolve.tools.release_artifact_provenance._tracked_status', return_value=b''))

    def test_artifact_hashes_and_source_inventory(self):
        import tarfile
        import zipfile
        from libreevolve.tools.release_artifact_provenance import RELEASE_ARTIFACT_PROVENANCE_SCHEMA, validate_release_artifact_provenance
        with zipfile.ZipFile(self.dist / 'fixture.whl', 'w') as archive:
            archive.writestr('fixture/__init__.py', '')
        with tarfile.open(self.dist / 'fixture.tar.gz', 'w:gz') as archive:
            archive.add(self.root / 'pyproject.toml', 'fixture/pyproject.toml')
        record = collect_release_artifact_provenance(self.root)
        self.assertEqual(record['schema'], RELEASE_ARTIFACT_PROVENANCE_SCHEMA)
        self.assertEqual(record['dist_dir'], 'dist')
        self.assertEqual(record['artifact_count'], 2)
        self.assertEqual({a['kind'] for a in record['artifacts']}, {'wheel', 'sdist'})
        self.assertEqual({a['filename'] for a in record['artifacts']}, {'fixture.whl', 'fixture.tar.gz'})
        self.assertTrue(all(len(a['sha256']) == 64 for a in record['artifacts']))
        self.assertEqual(set(record['source']['source_file_sha256']), {'.github/workflows/tests.yml', 'MANIFEST.in', 'pyproject.toml'})
        self.assertEqual(validate_release_artifact_provenance(record), [])
        self.identity.assert_called_once_with(self.root)
        self.status.assert_called_once_with(self.root)

    def test_write_and_validation(self):
        import json
        from libreevolve.tools.release_artifact_provenance import validate_release_artifact_provenance, write_release_artifact_provenance
        (self.dist / 'fixture.whl').write_bytes(b'wheel')
        record = collect_release_artifact_provenance(self.root)
        self.assertIn('provenance must include at least one wheel and one sdist', validate_release_artifact_provenance(record))
        output = self.dist / 'receipt.json'
        with self.assertRaises(ValueError):
            write_release_artifact_provenance(output, self.root)
        self.assertFalse(output.exists())
        (self.dist / 'fixture.tar.gz').write_bytes(b'sdist')
        self.status.return_value = b' M pyproject.toml\n'
        record = write_release_artifact_provenance(output, self.root)
        self.assertEqual(json.loads(output.read_text()), record)
        self.assertEqual(record['source']['git_commit'], 'a' * 40)
        self.assertTrue(record['source']['tracked_files_dirty'])

    def test_cli_sanitizes_capture_failures(self):
        from contextlib import redirect_stdout
        for failing, message in ((self.identity, 'Git identity capture timed out'),
                                 (self.status, 'Git status capture timed out'),
                                 (self.status, 'Git status command failed')):
            with self.subTest(message=message):
                self.identity.side_effect = None
                self.status.side_effect = None
                failing.side_effect = GitIdentityCaptureError(message)
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    main(['--root', str(self.root)])
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')
                self.assertIn(message, stderr.getvalue())
                self.assertFalse((self.dist / 'release_artifact_provenance.json').exists())

    def test_status_capture_is_bounded_and_sanitized(self):
        import subprocess
        with patch('libreevolve.tools.release_artifact_provenance.subprocess.Popen') as popen, \
             patch('libreevolve.tools.release_artifact_provenance._capture', return_value=b'') as capture:
            self.assertEqual(self.real_status(self.root), b'')
            self.assertEqual(popen.call_args.args[0], ['git', 'status', '--porcelain', '--untracked-files=no'])
            self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.DEVNULL)
            capture.assert_called_once_with(popen.return_value, limit=1_000_000, timeout=5.0)
            capture.side_effect = GitIdentityCaptureError('Git identity output was incomplete or oversized')
            with self.assertRaisesRegex(ValueError, 'incomplete or oversized'):
                self.real_status(self.root)
        with patch('libreevolve.tools.release_artifact_provenance.subprocess.Popen', side_effect=OSError('fictional secret')):
            with self.assertRaises(ValueError) as error:
                self.real_status(self.root)
            self.assertNotIn('fictional', str(error.exception))

if __name__ == '__main__':
    unittest.main()
