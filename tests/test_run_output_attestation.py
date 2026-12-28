import copy
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools import release_artifact_provenance as provenance


@pytest.fixture
def run(tmp_path):
    root = tmp_path / 'run'
    root.mkdir()
    (root / 'best.py').write_bytes(b'best evidence\n')
    (root / 'metrics.json').write_bytes(b'{"score": 1}\n')
    (root / 'nested').mkdir()
    (root / 'nested' / 'empty').write_bytes(b'')
    return root


def test_stable_inventory_and_receipt(run, tmp_path):
    receipt = tmp_path / 'receipt.json'
    original = provenance.write_run_output_attestation(run, receipt)
    assert [entry['path'] for entry in original['files']] == [
        'best.py', 'metrics.json', 'nested/empty'
    ]
    for path in run.rglob('*'):
        os.utime(path, None)
    assert provenance.collect_run_output_attestation(run) == original
    assert provenance.verify_run_output_attestation(run, receipt) == []
    expected = json.dumps(original, indent=2, sort_keys=True) + '\n'
    assert receipt.read_bytes() == expected.encode('utf-8')


@pytest.mark.parametrize('name', ['best.py', 'metrics.json'])
def test_one_byte_tampering(run, tmp_path, name):
    receipt = tmp_path / 'receipt.json'
    provenance.write_run_output_attestation(run, receipt)
    path = run / name
    data = path.read_bytes()
    path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    issues = provenance.verify_run_output_attestation(run, receipt)
    assert issues
    assert str(tmp_path) not in str(issues)
    assert 'best evidence' not in str(issues)


@pytest.mark.parametrize('change', ['add', 'remove'])
def test_changed_file_set(run, tmp_path, change):
    receipt = tmp_path / 'receipt.json'
    provenance.write_run_output_attestation(run, receipt)
    if change == 'add':
        (run / 'extra').write_text('extra')
    else:
        (run / 'best.py').unlink()
    assert provenance.verify_run_output_attestation(run, receipt)


def test_forged_aggregate(run, tmp_path):
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    record['aggregate_sha256'] = '0' * 64
    receipt.write_text(json.dumps(record))
    assert provenance.verify_run_output_attestation(run, receipt)


@pytest.mark.parametrize('bad_path', ['/absolute', '../escape', 'a/../b', 'a//b', './a', 'a/./b', 'a\x00b', '\ud800'])
def test_reject_bad_manifest_paths_before_scan(run, tmp_path, monkeypatch, bad_path):
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    record['files'][0]['path'] = bad_path
    record['aggregate_sha256'] = provenance._run_aggregate(record['files'])
    receipt.write_text(json.dumps(record))
    monkeypatch.setattr(provenance, 'collect_run_output_attestation', lambda _: pytest.fail('scanned invalid receipt'))
    assert provenance.verify_run_output_attestation(run, receipt)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
def test_posix_nonportable_names_round_trip(run, tmp_path):
    names = ['notes:final.txt', 'back\\slash', 'line\nbreak', 'control\x01', 'C:', 'é']
    for index, name in enumerate(names):
        (run / os.fsdecode(name.encode('utf-8'))).write_bytes(str(index).encode())
    (run / 'dir:with\\characters').mkdir()
    (run / 'dir:with\\characters' / 'child\tname').write_bytes(b'nested')
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    paths = [entry['path'] for entry in record['files']]
    assert set(names).issubset(paths)
    assert 'dir:with\\characters/child\tname' in paths
    assert json.loads(receipt.read_text(encoding='utf-8')) == record
    assert provenance.verify_run_output_attestation(run, receipt) == []
    (run / names[0]).write_bytes(b'changed')
    assert provenance.verify_run_output_attestation(run, receipt) == ['Run inventory does not match receipt']


def make_raw_file(root, name, contents):
    try:
        fd = os.open(os.fsencode(root) + b'/' + name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        if exc.errno in {errno.EINVAL, errno.EILSEQ, errno.ENOTSUP}:
            pytest.skip('filesystem does not support this byte filename')
        raise
    with os.fdopen(fd, 'wb') as handle:
        handle.write(contents)


def test_unsupported_raw_filename_skips_only_that_case(run, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError(errno.EILSEQ, 'invalid filename')

    monkeypatch.setattr(os, 'open', unsupported)
    with pytest.raises(pytest.skip.Exception, match='filesystem does not support'):
        make_raw_file(run, b'non-utf8-\xff', b'raw')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
def test_posix_invalid_utf8_name_round_trip(run, tmp_path):
    raw_name = b'non-utf8-\xff'
    make_raw_file(run, raw_name, b'raw')
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    assert raw_name.decode('utf-8', 'surrogateescape') in [entry['path'] for entry in record['files']]
    assert provenance.verify_run_output_attestation(run, receipt) == []


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
@pytest.mark.parametrize('invalid_byte', [False, True])
def test_cli_receipt_across_locales(run, tmp_path, invalid_byte):
    name = os.fsdecode('é'.encode('utf-8'))
    folder = run / name
    folder.mkdir()
    if invalid_byte:
        make_raw_file(folder, b'\xc3\xa9-\xff', b'evidence')
    else:
        (folder / name).write_bytes(b'evidence')

    def invoke(action, receipt, locale):
        env = dict(os.environ, LC_ALL=locale, PYTHONCOERCECLOCALE='0',
                   PYTHONUTF8='0' if locale == 'C' else '1')
        subprocess.run(
            [sys.executable, '-m', provenance.__name__, action, str(run), str(receipt)],
            env=env, check=True, timeout=10,
        )

    utf8 = tmp_path / 'utf8.json'
    ascii_locale = tmp_path / 'ascii.json'
    invoke('run-inventory', utf8, 'C.UTF-8')
    invoke('run-inventory', ascii_locale, 'C')
    assert utf8.read_bytes() == ascii_locale.read_bytes()
    record = json.loads(utf8.read_bytes())
    assert record['files'][-1]['path'] == ('é/é-\udcff' if invalid_byte else 'é/é')
    invoke('run-verify', utf8, 'C')
    invoke('run-verify', ascii_locale, 'C.UTF-8')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
def test_distinct_big5_aliases_keep_byte_paths(run, tmp_path, monkeypatch):
    # These distinct Big5 byte sequences both decode to the same character.
    names = [b'\xa2\xcc', b'\xa4\x51']
    assert names[0].decode('big5') == names[1].decode('big5')
    for name, contents in zip(names, [b'first', b'second']):
        make_raw_file(run, name, contents)
    walk = provenance.os.walk

    def require_byte_walk(root, *args, **kwargs):
        assert isinstance(root, bytes)
        return walk(root, *args, **kwargs)

    monkeypatch.setattr(provenance.os, 'walk', require_byte_walk)
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    entries = {entry['path']: entry['size_bytes'] for entry in record['files']}
    assert entries[names[0].decode('utf-8', 'surrogateescape')] == 5
    assert entries[names[1].decode('utf-8', 'surrogateescape')] == 6
    assert provenance.verify_run_output_attestation(run, receipt) == []


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
@pytest.mark.parametrize('action', ['run-inventory', 'run-verify'])
def test_cli_rejects_ambiguous_encoding_before_path_access(action, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'getfilesystemencoding', lambda: 'shift_jis')
    monkeypatch.setattr(provenance, '_receipt_outside_run', lambda *_: pytest.fail('used paths'))
    with pytest.raises(SystemExit) as error:
        provenance.main([action, 'run', 'receipt.json'])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == 'Run paths require UTF-8 or ASCII on POSIX. Use python -X utf8.\n'


@pytest.fixture
def big5_env(tmp_path):
    env = dict(os.environ, LC_ALL='zh_TW.BIG5', PYTHONCOERCECLOCALE='0', PYTHONUTF8='0')
    probe = subprocess.run(
        [sys.executable, '-c', 'import sys; print(sys.getfilesystemencoding())'],
        env=env, capture_output=True, timeout=10,
    )
    if probe.returncode or probe.stdout.strip() != b'big5':
        pytest.skip('Big5 filesystem encoding is unavailable')
    # Some filesystems reject the non-UTF-8 bytes used in these aliases.
    make_raw_file(tmp_path, b'probe-\xa2\xcc-\xa4\x51', b'')
    return env


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
@pytest.mark.parametrize('operand', ['root', 'receipt'])
@pytest.mark.parametrize('action', ['run-inventory', 'run-verify'])
def test_cli_rejects_big5_aliases(run, tmp_path, big5_env, operand, action):
    first = os.fsencode(tmp_path) + b'/\xa2\xcc'
    second = os.fsencode(tmp_path) + b'/\xa4\x51'
    if operand == 'root':
        for directory, contents in [(first, b'a'), (second, b'bb')]:
            os.mkdir(directory)
            make_raw_file(directory, b'child', contents)
        receipt = os.fsencode(tmp_path / 'receipt.json')
        requested = (first, receipt)
        sibling = (second, receipt)
    else:
        requested = (os.fsencode(run), first)
        sibling = (os.fsencode(run), second)

    def invoke(command, paths, *flags):
        return subprocess.run(
            [sys.executable, *flags, '-m', provenance.__name__, command, *paths],
            env=big5_env, capture_output=True, timeout=10,
        )

    if action == 'run-verify':
        # Only the sibling should verify. Big5 used to select it silently.
        assert invoke('run-inventory', sibling, '-X', 'utf8').returncode == 0
    result = invoke(action, requested)
    assert result.returncode == 2
    assert result.stdout == b''
    assert result.stderr == b'Run paths require UTF-8 or ASCII on POSIX. Use python -X utf8.\n'
    if action == 'run-inventory':
        assert not os.path.exists(requested[1])
        assert not os.path.exists(sibling[1])
        assert invoke(action, requested, '-X', 'utf8').returncode == 0
        assert os.path.exists(requested[1])
        assert invoke('run-verify', sibling, '-X', 'utf8').returncode == 1
    else:
        assert invoke(action, requested, '-X', 'utf8').returncode == 1
        assert invoke(action, sibling, '-X', 'utf8').returncode == 0


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
def test_big5_locale_matches_utf8_inventory(run, tmp_path, big5_env):
    for name, contents in [(b'\xa2\xcc', b'first'), (b'\xa4\x51', b'second')]:
        make_raw_file(run, name, contents)
    (run / 'folders').mkdir()
    for name in (b'\xa2\xcc', b'\xa4\x51'):
        directory = os.fsencode(run / 'folders') + b'/' + name
        os.mkdir(directory)
        make_raw_file(directory, b'child', name)
    big5_receipt = tmp_path / 'big5.json'
    utf8_receipt = tmp_path / 'utf8.json'
    # The Python API can still inventory raw entries under an ASCII-named root.
    subprocess.run(
        [sys.executable, '-c',
         'import sys\n'
         'from libreevolve.tools import release_artifact_provenance as provenance\n'
         'provenance.write_run_output_attestation(*sys.argv[1:])\n'
         'assert not provenance.verify_run_output_attestation(*sys.argv[1:])',
         str(run), str(big5_receipt)],
        env=big5_env, check=True, timeout=10,
    )
    subprocess.run([sys.executable, '-X', 'utf8', '-m', provenance.__name__, 'run-inventory',
                    str(run), str(utf8_receipt)], env=big5_env, check=True, timeout=10)
    assert big5_receipt.read_bytes() == utf8_receipt.read_bytes()


@pytest.mark.parametrize('mutation', ['duplicate', 'digest', 'size', 'schema', 'order', 'extra'])
def test_reject_malformed_receipts_before_scan(run, tmp_path, monkeypatch, mutation):
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    if mutation == 'duplicate':
        record['files'].append(copy.deepcopy(record['files'][0]))
    elif mutation == 'digest':
        record['files'][0]['sha256'] = 'z' * 64
    elif mutation == 'size':
        record['files'][0]['size_bytes'] = True
    elif mutation == 'schema':
        record['schema'] = 'invalid'
    elif mutation == 'order':
        record['files'].reverse()
    else:
        record['files'][0]['extra'] = 'invalid'
    receipt.write_text(json.dumps(record))
    monkeypatch.setattr(provenance, 'collect_run_output_attestation', lambda _: pytest.fail('scanned invalid receipt'))
    assert provenance.verify_run_output_attestation(run, receipt)


def test_duplicate_json_keys_rejected(run, tmp_path):
    receipt = tmp_path / 'receipt.json'
    receipt.write_text('{"schema":"one","schema":"two"}')
    assert provenance.verify_run_output_attestation(run, receipt)


@pytest.mark.parametrize('kind', ['file', 'directory'])
def test_links_rejected(run, tmp_path, kind):
    target = run / ('best.py' if kind == 'file' else 'nested')
    (run / 'link').symlink_to(target, target_is_directory=kind == 'directory')
    with pytest.raises(ValueError, match='link'):
        provenance.collect_run_output_attestation(run)
    assert not (tmp_path / 'receipt.json').exists()


@pytest.mark.parametrize('location', ['root', 'entry'])
def test_junctions_rejected_by_inventory_and_verification(run, tmp_path, monkeypatch, location):
    if location == 'entry' and os.name == 'posix':
        pytest.skip('directory junctions require Windows')
    receipt = tmp_path / 'receipt.json'
    provenance.write_run_output_attestation(run, receipt)
    junction = run if location == 'root' else run / 'nested'
    # Exercise the shared predicate's junction branch on every platform.
    monkeypatch.setattr(Path, 'is_junction', lambda path: path == junction, raising=False)
    with pytest.raises(ValueError, match='link'):
        provenance.collect_run_output_attestation(run)
    assert provenance.verify_run_output_attestation(run, receipt) == ['Unable to verify run receipt']


@pytest.mark.parametrize('destination', ['receipt', 'symlink', 'dangling_symlink'])
def test_inventory_does_not_overwrite_existing_destination(run, tmp_path, destination):
    receipt = tmp_path / 'receipt.json'
    target = tmp_path / 'target.json'
    if destination == 'receipt':
        provenance.write_run_output_attestation(run, receipt)
        original = receipt.read_bytes()
        (run / 'best.py').write_bytes(b'changed evidence')
    else:
        if destination == 'symlink':
            target.write_bytes(b'protected evidence')
        receipt.symlink_to(target)
        original = target.read_bytes() if target.exists() else None
    with pytest.raises(ValueError, match='^Unable to write receipt$'):
        provenance.write_run_output_attestation(run, receipt)
    if destination == 'receipt':
        assert receipt.read_bytes() == original
        assert provenance.verify_run_output_attestation(run, receipt)
    else:
        assert receipt.is_symlink()
        assert (target.read_bytes() if target.exists() else None) == original


@pytest.mark.parametrize('target_exists', [True, False])
def test_receipt_link_rejected_before_open(run, tmp_path, monkeypatch, target_exists):
    receipt = tmp_path / 'receipt.json'
    target = tmp_path / 'target.json'
    if target_exists:
        target.write_bytes(b'protected evidence')
    receipt.symlink_to(target)

    def unexpected_open(*args, **kwargs):
        pytest.fail('attempted to open a linked receipt')

    monkeypatch.setattr(Path, 'open', unexpected_open)
    with pytest.raises(ValueError, match='^Unable to write receipt$'):
        provenance.write_run_output_attestation(run, receipt)


def test_receipt_must_stay_outside_run(run):
    receipt = run / 'receipt.json'
    with pytest.raises(ValueError):
        provenance.write_run_output_attestation(run, receipt)
    assert not receipt.exists()


@pytest.mark.parametrize('relative', ['receipt.json', 'nested/receipt.json'])
def test_receipt_rejected_through_mixed_case_alias(run, relative, monkeypatch):
    alias = run.with_name('Run')
    receipt = alias / relative
    if not alias.exists():
        # Simulate a case-preserving volume where resolve retains the alias.
        alias.symlink_to(run, target_is_directory=True)
        resolve = Path.resolve

        def preserve_alias(path, *args, **kwargs):
            if path == receipt:
                return resolve(run.parent) / alias.name / relative
            return resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'resolve', preserve_alias)

    assert alias.samefile(run)
    with pytest.raises(ValueError, match='Receipt must be outside the run directory'):
        provenance.write_run_output_attestation(run, receipt)
    assert not (run / relative).exists()

    receipt.write_text('{}')
    assert provenance.verify_run_output_attestation(run, receipt) == ['Unable to verify run receipt']


@pytest.fixture
def utf8_cli(monkeypatch):
    # These in-process tests pass paths directly and exercise behavior after parsing.
    monkeypatch.setattr(sys, 'getfilesystemencoding', lambda: 'utf-8')


def test_cli_inventory_and_verification(run, tmp_path, capsys, utf8_cli):
    receipt = tmp_path / 'receipt.json'
    assert provenance.main(['run-inventory', str(run), str(receipt)]) == 0
    assert provenance.main(['run-verify', str(run), str(receipt)]) == 0
    (run / 'best.py').write_bytes(b'changed')
    assert provenance.main(['run-verify', str(run), str(receipt)]) == 1
    captured = capsys.readouterr()
    assert str(tmp_path) not in captured.out + captured.err
    assert 'changed' not in captured.out + captured.err


@pytest.mark.parametrize('action', ['run-inventory', 'run-verify'])
@pytest.mark.parametrize('arguments', [
    ['split', 'directory', '/private/receipt.json'],
    ['--private-path=/private/receipt.json'],
    ['/private/run'],
])
def test_cli_parse_errors_do_not_expose_arguments(action, arguments, capsys):
    with pytest.raises(SystemExit) as error:
        provenance.main([action, *arguments])
    assert error.value.code != 0
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == 'Invalid run command arguments\n'


def test_hard_link_and_failed_write(run, tmp_path):
    os.link(run / 'best.py', run / 'hardlink')
    receipt = tmp_path / 'receipt.json'
    with pytest.raises(ValueError, match='link'):
        provenance.write_run_output_attestation(run, receipt)
    assert not receipt.exists()


def test_receipt_inside_run_rejected_by_verifier(run):
    receipt = run / 'receipt.json'
    receipt.write_text('{}')
    assert provenance.verify_run_output_attestation(run, receipt)


def test_io_failure_does_not_expose_path(run, tmp_path, monkeypatch):
    receipt = tmp_path / 'receipt.json'
    def fail(*args, **kwargs):
        raise OSError('private host and contents')
    monkeypatch.setattr(provenance.os, 'walk', fail)
    with pytest.raises(ValueError) as error:
        provenance.write_run_output_attestation(run, receipt)
    assert 'private' not in str(error.value)
    assert not receipt.exists()


@pytest.mark.skipif(os.name != 'posix', reason='Requires POSIX FIFOs')
def test_cli_verify_rejects_fifo_without_writer(run, tmp_path):
    receipt = tmp_path / 'receipt.json'
    os.mkfifo(receipt)
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', '-m', provenance.__name__, 'run-verify', str(run), str(receipt)],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 1
    assert result.stdout == ''
    assert result.stderr == 'Unable to verify run receipt\n'


def test_cli_inventory_walk_recursion_error(run, tmp_path, monkeypatch, capsys, utf8_cli):
    receipt = tmp_path / 'receipt.json'

    def fail(*args, **kwargs):
        raise RecursionError('private directory')

    monkeypatch.setattr(provenance.os, 'walk', fail)
    with pytest.raises(SystemExit) as error:
        provenance.main(['run-inventory', str(run), str(receipt)])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == 'Unable to inventory run files\n'
    assert not receipt.exists()


def test_run_commands_and_release_comparison_share_cli(run, tmp_path, monkeypatch, capsys, utf8_cli):
    receipt = tmp_path / 'receipt.json'
    for action in ('run-inventory', 'run-verify'):
        monkeypatch.setattr(sys, 'argv', ['provenance', action, str(run), str(receipt)])
        assert provenance.main() == 0

    calls = []
    def load(root, dist, epoch):
        calls.append((root, dist, epoch))
        return dist

    monkeypatch.setattr(provenance, '_load_and_verify_directory', load)
    monkeypatch.setattr(provenance, 'compare_release_artifact_provenance',
                        lambda first, second, epoch: {'match': first == second})
    monkeypatch.setattr(sys, 'argv', ['provenance', '--root', str(tmp_path),
                                    '--dist', 'first', '--compare-dist', 'second',
                                    '--source-date-epoch', '123'])
    assert provenance.main() == 1
    assert calls == [(tmp_path, 'first', 123), (tmp_path, 'second', 123)]
    assert '"match": false' in capsys.readouterr().out
