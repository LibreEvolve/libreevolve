import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import pytest

from libreevolve.tools.witness_export import _export_matrix_fixture_run, export_witness


def witness():
    return {"schema": "libreevolve.tensor_rank_witness", "version": 1,
            "field": "Q", "n": 1, "m": 1, "p": 1, "rank": 1,
            "u": [[Fraction(1, 2)]], "v": [[2]], "w": [[1]]}


def claim():
    return {"field": "Q", "expected_shape": [1, 1, 1], "claimed_rank": 1}


def run_bundle(path, cwd):
    return subprocess.run([sys.executable, "-I", str(path / "verify.py")],
                          cwd=cwd, capture_output=True, text=True)


def test_export_independent_and_deterministic(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    export_witness(witness(), claim(), a)
    export_witness(witness(), claim(), b)
    for name in ('witness.json', 'verify.py', 'SHA256SUMS'):
        assert (a / name).read_bytes() == (b / name).read_bytes()
    lines = (a / 'SHA256SUMS').read_text().splitlines()
    for line in lines:
        digest, name = line.split('  ')
        assert hashlib.sha256((a / name).read_bytes()).hexdigest() == digest
    assert json.loads((a / 'witness.json').read_text())['witness']['u'] == [['1/2']]
    result = run_bundle(a, tmp_path)
    assert result.returncode == 0, result.stderr
    assert 'upper bound' in result.stdout and '1' in result.stdout


@pytest.mark.parametrize('change', ['coefficient', 'rank', 'field', 'shape'])
def test_standalone_rejects_tampering(tmp_path, change):
    out = tmp_path / 'bundle'
    export_witness(witness(), claim(), out)
    path = out / 'witness.json'
    data = json.loads(path.read_text())
    if change == 'coefficient':
        data['witness']['u'][0][0] = '3/4'
    elif change == 'rank':
        data['claim']['claimed_rank'] = 2
    elif change == 'field':
        data['claim']['field'] = 'F2'
    else:
        data['claim']['expected_shape'] = [1, 2, 1]
    path.write_text(json.dumps(data))
    assert run_bundle(out, tmp_path).returncode != 0


@pytest.mark.parametrize('mutation', ['rank', 'invalid', 'field', 'shape', 'float', 'claim'])
def test_refusal_has_no_output(tmp_path, mutation):
    w, c = witness(), claim()
    if mutation == 'rank': w['rank'] = 2
    if mutation == 'invalid': w['w'] = [[0]]
    if mutation == 'field': c['field'] = 'Z'
    if mutation == 'shape': c['expected_shape'] = [1, 2, 1]
    if mutation == 'float': w['u'] = [[0.5]]
    if mutation == 'claim': c['claimed_rank'] = True
    dest = tmp_path / 'bundle'
    with pytest.raises(ValueError):
        export_witness(w, c, dest)
    assert not dest.exists()


def test_collision_and_concurrent_export(tmp_path):
    dest = tmp_path / 'bundle'
    def go():
        try:
            export_witness(witness(), claim(), dest)
            return 'ok'
        except FileExistsError:
            return 'exists'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: go(), range(2))) == ['exists', 'ok']
    before = {p.name: p.read_bytes() for p in dest.iterdir()}
    with pytest.raises(FileExistsError): export_witness(witness(), claim(), dest)
    assert before == {p.name: p.read_bytes() for p in dest.iterdir()}
    assert run_bundle(dest, tmp_path).returncode == 0


@pytest.mark.parametrize('field,coefficient', [
    ('Z', 1), ('R', '1/2'), ('C', ['1/2', 0]), ('F2', 1),
])
def test_fields(tmp_path, field, coefficient):
    w, c = witness(), claim()
    w['field'] = c['field'] = field
    w['u'] = [[coefficient]]
    w['v'] = [[2 if field in ('R', 'C') else 1]]
    export_witness(w, c, tmp_path / 'bundle')
    assert run_bundle(tmp_path / 'bundle', tmp_path).returncode == 0


def test_write_failure_removes_partial_bundle(tmp_path, monkeypatch):
    destination = tmp_path / 'bundle'
    original = Path.write_bytes
    def fail(path, data):
        if path.name == 'witness.json':
            raise OSError('simulated write error')
        return original(path, data)
    monkeypatch.setattr(Path, 'write_bytes', fail)
    with pytest.raises(OSError):
        export_witness(witness(), claim(), destination)
    assert not destination.exists()


def test_existing_file_and_symlink_are_preserved(tmp_path):
    target = tmp_path / 'target'
    target.write_text('keep')
    link = tmp_path / 'link'
    link.symlink_to(target)
    for dest in (target, link):
        with pytest.raises(FileExistsError):
            export_witness(witness(), claim(), dest)
        assert target.read_text() == 'keep'


@pytest.mark.parametrize('crlf', [False, True])
def test_export_includes_full_license_and_hashes_it(tmp_path, monkeypatch, crlf):
    if crlf:
        from libreevolve.problems.benchmarks import tensor_rank_witness
        from libreevolve.tools import witness_check

        for module in (tensor_rank_witness, witness_check):
            source = Path(module.__file__).read_bytes().replace(b'\r\n', b'\n')
            copy = tmp_path / (module.__name__.rsplit('.', 1)[-1] + '.py')
            copy.write_bytes(source.replace(b'\n', b'\r\n'))
            monkeypatch.setattr(module, '__file__', str(copy))
    out = export_witness(witness(), claim(), tmp_path / 'bundle')
    license_text = (Path(__file__).resolve().parents[2] / 'LICENSE').read_text()
    verifier = (out / 'verify.py').read_text()
    notice = ''.join('# ' + line if line.strip() else '#' + line
                     for line in license_text.splitlines(keepends=True))
    assert verifier.startswith(notice)
    sums = (out / 'SHA256SUMS').read_text()
    assert hashlib.sha256((out / 'verify.py').read_bytes()).hexdigest() + '  verify.py' in sums
    assert run_bundle(out, tmp_path).returncode == 0


@pytest.mark.parametrize('digits,sign', [(4300, 1), (4301, 1), (4301, -1)])
def test_isolated_integer_digit_limit(tmp_path, digits, sign):
    old_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        w, c = witness(), claim()
        w['field'] = c['field'] = 'F2'
        w['u'] = [[sign * (10 ** (digits - 1) + 1)]]
        w['v'] = [[1]]
        dest = tmp_path / 'bundle'
        if digits > sys.int_info.default_max_str_digits:
            with pytest.raises(ValueError, match='digit limit'):
                export_witness(w, c, dest)
            assert not dest.exists()
            w['u'] = [[1]]
            export_witness(w, c, dest)
            payload = dest / 'witness.json'
            data = json.loads(payload.read_bytes())
            data['witness']['u'] = [[sign * (10 ** (digits - 1) + 1)]]
            payload.write_text(json.dumps(data))
            result = subprocess.run(
                [sys.executable, '-I', str(dest / 'verify.py')], cwd=tmp_path,
                capture_output=True, text=True,
                env={**os.environ, 'PYTHONINTMAXSTRDIGITS': '0'})
            assert result.returncode != 0
            assert 'limit' in result.stderr
        else:
            export_witness(w, c, dest)
            result = run_bundle(dest, tmp_path)
            assert result.returncode == 0, result.stderr
    finally:
        sys.set_int_max_str_digits(old_limit)


def test_public_interfaces_are_annotated():
    import inspect
    from libreevolve.tools import witness_check, witness_export

    for function in (witness_export.export_witness, witness_check.check_bundle,
                     witness_check.main):
        signature = inspect.signature(function)
        assert signature.return_annotation is not inspect.Signature.empty
        assert all(p.annotation is not inspect.Parameter.empty
                   for p in signature.parameters.values())


def test_documented_invocation_and_roadmap():
    root = Path(__file__).resolve().parents[2]
    guide = (root / 'docs/benchmark-evidence.md').read_text()
    roadmap = (root / 'docs/roadmap.md').read_text()
    assert 'python -I /path/to/bundle/verify.py' in guide
    assert 'trusted digest' in guide
    math_section = roadmap.split('### 7. Math & Systems Benchmarks')[1].split('### 8.')[0]
    assert 'tools.witness_export.export_witness' in math_section
    assert 'Saved-run witness discovery and CLI integration remain planned' in math_section


@pytest.mark.parametrize('field', ['Q', 'R', 'C'])
def test_large_fraction_round_trip(tmp_path, field):
    w, c = witness(), claim()
    w['field'] = c['field'] = field
    scale = 10 ** 64
    if field == 'Q':
        w['u'], w['v'] = [[Fraction(1, scale)]], [[scale]]
    elif field == 'R':
        w['u'], w['v'] = [[Fraction(-scale, 3)]], [[Fraction(-3, scale)]]
    else:
        w['u'], w['v'] = [[[0, Fraction(-1, scale)]]], [[[0, scale]]]
    out = export_witness(w, c, tmp_path / 'bundle')
    result = run_bundle(out, tmp_path)
    assert result.returncode == 0, result.stderr
    if field == 'Q':
        path = out / 'witness.json'
        data = json.loads(path.read_bytes())
        assert data['witness']['u'] == [[{'$fraction': [1, scale]}]]
        for parts in ([2, scale], [True, scale], [1, 0], [1, scale, 1]):
            data['witness']['u'][0][0]['$fraction'] = parts
            path.write_text(json.dumps(data))
            result = run_bundle(out, tmp_path)
            assert result.returncode == 1
            assert 'Verification failed' in result.stderr


@pytest.mark.parametrize('extra', [0, 1])
def test_fraction_digit_limit(tmp_path, extra):
    scale = 10 ** (sys.int_info.default_max_str_digits - 1 + extra)
    w = witness()
    w['u'], w['v'] = [[Fraction(3, scale)]], [[Fraction(scale, 3)]]
    out = tmp_path / 'bundle'
    old_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        if extra:
            with pytest.raises(ValueError, match='digit limit'):
                export_witness(w, claim(), out)
            assert not out.exists()
        else:
            export_witness(w, claim(), out)
            result = run_bundle(out, tmp_path)
            assert result.returncode == 0, result.stderr
    finally:
        sys.set_int_max_str_digits(old_limit)


def _matrix_fixture_run():
    root = Path(__file__).resolve().parents[2]
    fixture = (root / 'libreevolve/problems/benchmarks/artifacts/matrix_evolution_fixture/'
               'matrix/mm_2x2x2/evolution_seed_0.json')
    return json.loads(fixture.read_text())


def test_matrix_fixture_run_exports_and_verifies_in_isolated_process(tmp_path):
    run = _matrix_fixture_run()
    out = _export_matrix_fixture_run(run, tmp_path / 'bundle')
    unrelated = tmp_path / 'unrelated'
    unrelated.mkdir()
    result = subprocess.run([sys.executable, '-I', '-S', str(out / 'verify.py')],
                            cwd=unrelated, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'Verified upper bound: rank(<2,2,2>) <= 7 over Z\n'


@pytest.mark.parametrize('mutation', [
    'factor', 'stale_rank', 'missing_final', 'conflicting_field',
    'certificate_shape', 'certificate_rank', 'boolean_rank',
    'reordered_factors', 'certificate_evidence', 'conflicting_target', 'missing_target',
])
def test_matrix_fixture_run_refusal_has_no_output(tmp_path, mutation):
    run = _matrix_fixture_run()
    if mutation == 'factor':
        run['final']['decomposition']['u'][0][0] = 0
    elif mutation == 'stale_rank':
        run['final']['rank'] = 8
    elif mutation == 'missing_final':
        del run['final']
    elif mutation == 'conflicting_field':
        run['final']['certificate']['field'] = 'Q'
    elif mutation == 'certificate_shape':
        run['final']['certificate']['shape'] = [2, 2, 3]
    elif mutation == 'certificate_rank':
        run['final']['certificate']['claimed_rank'] = 8
    elif mutation == 'reordered_factors':
        for factor in ('u', 'v', 'w'):
            rows = run['final']['decomposition'][factor]
            rows[0], rows[1] = rows[1], rows[0]
    elif mutation == 'certificate_evidence':
        run['final']['certificate']['effective_rank'] = 99
    elif mutation == 'conflicting_target':
        run['target_id'] = 'mm_3x3x3'
    elif mutation == 'missing_target':
        del run['target_id']
    else:
        run['final']['rank'] = True
    destination = tmp_path / 'bundle'
    with pytest.raises(ValueError):
        _export_matrix_fixture_run(run, destination)
    assert not destination.exists()
