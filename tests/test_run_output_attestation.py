import copy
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
    assert json.loads(receipt.read_text()) == original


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
    # POSIX filenames may contain bytes that are not valid UTF-8.
    raw_name = b'non-utf8-\xff'
    fd = os.open(os.fsencode(run) + b'/' + raw_name, os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, b'raw')
    os.close(fd)
    receipt = tmp_path / 'receipt.json'
    record = provenance.write_run_output_attestation(run, receipt)
    paths = [entry['path'] for entry in record['files']]
    assert set(names).issubset(paths)
    assert 'dir:with\\characters/child\tname' in paths
    assert raw_name.decode('utf-8', 'surrogateescape') in paths
    assert json.loads(receipt.read_text(encoding='utf-8')) == record
    assert provenance.verify_run_output_attestation(run, receipt) == []
    (run / names[0]).write_bytes(b'changed')
    assert provenance.verify_run_output_attestation(run, receipt) == ['Run inventory does not match receipt']


@pytest.mark.skipif(os.name != 'posix', reason='POSIX filename semantics required')
def test_cli_receipt_across_locales(run, tmp_path):
    folder = run / os.fsdecode(b'\xc3\xa9')
    folder.mkdir()
    (folder / os.fsdecode(b'\xc3\xa9-\xff')).write_bytes(b'evidence')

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
    assert record['files'][-1]['path'] == 'é/é-\udcff'
    invoke('run-verify', utf8, 'C')
    invoke('run-verify', ascii_locale, 'C.UTF-8')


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


def test_cli_inventory_and_verification(run, tmp_path, capsys):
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
        [sys.executable, '-m', provenance.__name__, 'run-verify', str(run), str(receipt)],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 1
    assert result.stdout == ''
    assert result.stderr == 'Unable to verify run receipt\n'


def test_cli_inventory_walk_recursion_error(run, tmp_path, monkeypatch, capsys):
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
