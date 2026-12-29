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


class ReproducibilityTests(unittest.TestCase):
    def setUp(self):
        import copy
        self.copy = copy.deepcopy
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        (self.root / 'pyproject.toml').write_text('[project]\nname="fixture"\n')
        (self.root / 'MANIFEST.in').write_text('fixture\n')
        for directory in ('first', 'second'):
            dist = self.root / directory
            dist.mkdir()
            (dist / 'fixture.whl').write_bytes(b'wheel')
            (dist / 'fixture.tar.gz').write_bytes(b'sdist')
        self.enterContext(patch('libreevolve.tools.release_artifact_provenance.capture_git_identity', return_value='a' * 40))
        self.enterContext(patch('libreevolve.tools.release_artifact_provenance._tracked_status', return_value=b''))
        self.first = collect_release_artifact_provenance(self.root, 'first')
        self.second = collect_release_artifact_provenance(self.root, 'second')

    def compare(self, first=None, second=None, epoch=1700000000):
        from libreevolve.tools.release_artifact_provenance import compare_release_artifact_provenance
        return compare_release_artifact_provenance(first or self.first, second or self.second, epoch)

    def test_matching_and_order_independent(self):
        self.second['artifacts'].reverse()
        self.assertEqual(self.compare(), {'match': True, 'differences': []})

    def test_byte_and_filename_differences(self):
        (self.root / 'second/fixture.whl').write_bytes(b'WHEEL')
        second = collect_release_artifact_provenance(self.root, 'second')
        result = self.compare(second=second)
        self.assertFalse(result['match'])
        self.assertIn('fixture.whl: sha256 differs', result['differences'])
        (self.root / 'second/extra.whl').write_bytes(b'extra')
        second = collect_release_artifact_provenance(self.root, 'second')
        self.assertIn('extra.whl: only in second', self.compare(second=second)['differences'])
        self.assertNotIn(str(self.root), str(self.compare(second=second)))

    def test_invalid_and_differing_sources_are_rejected(self):
        for change in ('incomplete', 'commit', 'dirty', 'hash', 'duplicate', 'path'):
            record = self.copy(self.second)
            if change == 'incomplete':
                record['artifacts'].pop()
                record['artifact_count'] -= 1
            elif change == 'commit':
                record['source']['git_commit'] = 'b' * 40
            elif change == 'dirty':
                record['source']['tracked_files_dirty'] = True
            elif change == 'hash':
                record['source']['source_file_sha256']['pyproject.toml'] = 'b' * 64
            elif change == 'duplicate':
                record['artifacts'].append(self.copy(record['artifacts'][0]))
                record['artifact_count'] += 1
            else:
                record['artifacts'][0]['filename'] = str(self.root / 'secret.whl')
            with self.subTest(change=change), self.assertRaises(ValueError) as error:
                self.compare(second=record)
            self.assertNotIn(str(self.root), str(error.exception))
        for epoch in (None, -1, True, '1700000000'):
            with self.subTest(epoch=epoch), self.assertRaises(ValueError):
                self.compare(epoch=epoch)

    def test_cli_comparison_exit_status_and_no_write(self):
        from contextlib import redirect_stdout
        import json
        (self.root / 'first/release_artifact_provenance.json').write_text(json.dumps(self.first))
        for data, status in ((b'wheel', 0), (b'changed', 1)):
            (self.root / 'second/fixture.whl').write_bytes(data)
            record = collect_release_artifact_provenance(self.root, 'second')
            (self.root / 'second/release_artifact_provenance.json').write_text(json.dumps(record))
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                result = main(['--root', str(self.root), '--dist', 'first',
                               '--compare-dist', 'second', '--source-date-epoch', '1700000000'])
            self.assertEqual(result, status)
            self.assertNotIn(str(self.root), stdout.getvalue())
        (self.root / 'second/fixture.tar.gz').unlink()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(['--root', str(self.root), '--dist', 'first',
                  '--compare-dist', 'second', '--source-date-epoch', '1700000000'])
        self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.root / 'dist/release_artifact_provenance.json').exists())

    def test_cli_uses_saved_source_and_checks_each_inventory(self):
        import json
        from contextlib import redirect_stdout
        args = ['--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                '--source-date-epoch', '1700000000']
        for name, record in (('first', self.first), ('second', self.second)):
            (self.root / name / 'release_artifact_provenance.json').write_text(json.dumps(record))
        for change in ('commit', 'dirty', 'first tampered', 'second tampered', 'extra', 'invalid json', 'invalid kind'):
            with self.subTest(change=change):
                record = self.copy(self.second)
                target = self.root / 'second/release_artifact_provenance.json'
                if change == 'commit':
                    record['source']['git_commit'] = 'b' * 40
                elif change == 'dirty':
                    record['source']['tracked_files_dirty'] = True
                elif change == 'invalid kind':
                    record['artifacts'][0]['kind'] = []
                target.write_text('{' if change == 'invalid json' else json.dumps(record))
                if change.endswith('tampered'):
                    (self.root / change.split()[0] / 'fixture.whl').write_bytes(b'tampered')
                if change == 'extra':
                    (self.root / 'second/extra.whl').write_bytes(b'extra')
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    main(args)
                self.assertEqual(error.exception.code, 2)
                self.assertNotIn(str(self.root), stdout.getvalue() + stderr.getvalue())
                (self.root / 'first/fixture.whl').write_bytes(b'wheel')
                (self.root / 'second/fixture.whl').write_bytes(b'wheel')
                (self.root / 'second/extra.whl').unlink(missing_ok=True)

    def test_cli_io_errors_do_not_expose_paths(self):
        import json
        from contextlib import redirect_stdout
        for name, record in (('first', self.first), ('second', self.second)):
            (self.root / name / 'release_artifact_provenance.json').write_text(json.dumps(record))
        for name in ('first', 'second'):
            with self.subTest(name=name):
                broken = self.root / name / 'broken.whl'
                broken.mkdir()
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    main(['--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                          '--source-date-epoch', '1700000000'])
                self.assertEqual(error.exception.code, 2)
                self.assertNotIn(str(self.root), stdout.getvalue() + stderr.getvalue())
                self.assertIn('Unable to read comparison artifacts or provenance', stderr.getvalue())
                broken.rmdir()

    @unittest.skipUnless(__import__('os').name == 'posix', 'requires POSIX FIFOs')
    def test_cli_rejects_fifo_receipts_and_artifacts_without_blocking(self):
        import json
        import os
        import subprocess
        import sys

        for name, record in (('first', self.first), ('second', self.second)):
            (self.root / name / 'release_artifact_provenance.json').write_text(json.dumps(record))
        for directory in ('first', 'second'):
            for target in ('release_artifact_provenance.json', 'extra.whl', 'fixture.whl'):
                for symlink in (False, True):
                    with self.subTest(directory=directory, target=target, symlink=symlink):
                        path = self.root / directory / target
                        original = path.read_bytes() if path.exists() else None
                        path.unlink(missing_ok=True)
                        fifo = path.with_name('pipe') if symlink else path
                        os.mkfifo(fifo)
                        if symlink:
                            path.symlink_to(fifo.name)
                        try:
                            result = subprocess.run(
                                [sys.executable, '-m', 'libreevolve.tools.release_artifact_provenance',
                                 '--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                                 '--source-date-epoch', '1700000000'],
                                capture_output=True, text=True, timeout=5)
                            self.assertEqual(result.returncode, 2)
                            self.assertEqual(result.stdout, '')
                            self.assertIn('Unable to read comparison artifacts or provenance', result.stderr)
                            self.assertNotIn(str(self.root), result.stderr)
                            self.assertNotIn(target, result.stderr)
                            self.assertNotIn('Traceback', result.stderr)
                        finally:
                            path.unlink()
                            if symlink:
                                fifo.unlink()
                            if original is not None:
                                path.write_bytes(original)

    def test_cli_rejects_duplicate_json_keys_in_either_record(self):
        import json
        from contextlib import redirect_stdout
        args = ['--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                '--source-date-epoch', '1700000000']
        for name, record in (('first', self.first), ('second', self.second)):
            (self.root / name / 'release_artifact_provenance.json').write_text(json.dumps(record))
        for name in ('first', 'second'):
            path = self.root / name / 'release_artifact_provenance.json'
            original = path.read_text()
            for key in ('tracked_files_dirty', 'schema', 'filename', 'pyproject.toml'):
                with self.subTest(name=name, key=key):
                    if key == 'tracked_files_dirty':
                        bad = original.replace('"tracked_files_dirty": false',
                                               '"tracked_files_dirty": true, "tracked_files_dirty": false')
                    else:
                        bad = original.replace('"' + key + '":', '"' + key + '": null, "' + key + '":', 1)
                    self.assertNotEqual(bad, original)
                    path.write_text(bad)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                        main(args)
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertIn('Invalid comparison provenance JSON', stderr.getvalue())
                    self.assertNotIn(str(self.root), stderr.getvalue())
            path.write_text(original)

    def test_cli_rejects_fractional_artifact_count_in_either_record(self):
        import json
        from contextlib import redirect_stdout
        args = ['--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                '--source-date-epoch', '1700000000']
        for target in ('first', 'second'):
            with self.subTest(target=target):
                for name, record in (('first', self.first), ('second', self.second)):
                    raw = json.dumps(record)
                    if name == target:
                        # Keep the fractional token intact until the CLI decodes it.
                        raw = raw.replace('"artifact_count": 2', '"artifact_count": 2.0000000000000001')
                    (self.root / name / 'release_artifact_provenance.json').write_text(raw)
                stdout = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    main(args)
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')

    def test_cli_rejects_nonfinite_constants_in_either_record(self):
        import json
        from contextlib import redirect_stdout
        args = ['--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                '--source-date-epoch', '1700000000']
        for target in ('first', 'second'):
            for token in ('NaN', 'Infinity', '-Infinity'):
                with self.subTest(target=target, token=token):
                    for name, record in (('first', self.first), ('second', self.second)):
                        if name == target:
                            record = dict(record, dist_dir=float(token))
                        path = self.root / name / 'release_artifact_provenance.json'
                        path.write_text(json.dumps(record, allow_nan=True))
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                        main(args)
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertIn('Invalid comparison provenance JSON', stderr.getvalue())
                    self.assertNotIn(str(self.root), stderr.getvalue())

    def test_cli_rejects_deep_json_without_traceback(self):
        import json
        import subprocess
        import sys
        for name, record in (('first', self.first), ('second', self.second)):
            (self.root / name / 'release_artifact_provenance.json').write_text(json.dumps(record))
        for name in ('first', 'second'):
            with self.subTest(name=name):
                path = self.root / name / 'release_artifact_provenance.json'
                original = path.read_text()
                path.write_text('[' * 10000 + '0' + ']' * 10000)
                result = subprocess.run(
                    [sys.executable, '-m', 'libreevolve.tools.release_artifact_provenance',
                     '--root', str(self.root), '--dist', 'first', '--compare-dist', 'second',
                     '--source-date-epoch', '1700000000'], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn('Invalid comparison provenance JSON', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn(str(self.root), result.stdout + result.stderr)
                self.assertNotIn(sys.prefix, result.stdout + result.stderr)
                path.write_text(original)

    def test_offline_fixed_epoch_builds_have_identical_digests(self):
        import hashlib
        import os
        import shutil
        import subprocess
        import sys
        import tarfile
        import zipfile

        # Exercise the project's real backend and build the wheel from its sdist.
        checkout = Path(__file__).resolve().parents[1]
        package = self.root / 'package'
        (package / 'libreevolve').mkdir(parents=True)
        for name in ('pyproject.toml', 'setup.py', 'MANIFEST.in', 'LICENSE', 'libreevolve/__init__.py'):
            shutil.copyfile(checkout / name, package / name)
        executable = package / 'release-helper.sh'
        executable.write_text('#!/bin/sh\n')
        executable.chmod(0o755)
        with (package / 'MANIFEST.in').open('a') as manifest:
            manifest.write('\ninclude release-helper.sh\n')
        epoch = 1700000000
        env = dict(os.environ, SOURCE_DATE_EPOCH=str(epoch), PIP_NO_INDEX='1', UV_OFFLINE='1')
        records = []
        digests = []
        for index, build_umask in ((1, 0o022), (2, 0o077), (3, 0o022)):
            # Force different source timestamps even if the builds finish in one second.
            mtime = epoch + 10 * index
            os.utime(package / 'libreevolve/__init__.py', (mtime, mtime))
            output = self.root / f'build{index}'
            old_umask = os.umask(build_umask)
            try:
                subprocess.run(
                    [sys.executable, '-m', 'build', '--no-isolation', '--outdir', str(output), str(package)],
                    env=env, check=True, capture_output=True,
                )
            finally:
                os.umask(old_umask)
            record = collect_release_artifact_provenance(package, output)
            self.assertIn('setup.py', record['source']['source_file_sha256'])
            records.append(record)
            wheel, = output.glob('*.whl')
            sdist, = output.glob('*.tar.gz')
            digests.append({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (wheel, sdist)})
            with zipfile.ZipFile(wheel) as archive:
                wheel_modes = {
                    name: info.external_attr >> 16 & 0o777
                    for name, info in ((item.filename, item) for item in archive.infolist())
                    if not info.is_dir()
                }
            self.assertTrue(wheel_modes)
            self.assertTrue(all(mode in (0o644, 0o755) for mode in wheel_modes.values()))
            self.assertEqual(wheel_modes['libreevolve/__init__.py'], 0o644)
            self.assertEqual(int.from_bytes(sdist.read_bytes()[4:8], 'little'), epoch)
            with tarfile.open(sdist) as archive:
                self.assertTrue(all(member.mtime == epoch for member in archive))
                members = archive.getmembers()
                self.assertTrue(all(member.mode == 0o755 for member in members if member.isdir()))
                files = {member.name.rsplit('/', 1)[-1]: member for member in members if member.isfile()}
                self.assertEqual(files['release-helper.sh'].mode, 0o755)
                self.assertTrue(all(
                    member.mode == (0o755 if member.name.endswith('/release-helper.sh') else 0o644)
                    for member in files.values()
                ))

        self.assertEqual(digests[0], digests[1])
        self.assertEqual(digests[0], digests[2])
        self.assertEqual(self.compare(records[0], records[2], epoch=epoch), {'match': True, 'differences': []})


if __name__ == '__main__':
    unittest.main()
