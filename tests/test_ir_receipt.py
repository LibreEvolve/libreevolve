import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools.ir_receipt import validate

FIXTURE = Path(__file__).parent / 'fixtures' / 'ir_receipt' / 'valid.json'


def receipt():
    return json.loads(FIXTURE.read_text())


def test_real_entry_point():
    result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.ir_receipt', str(FIXTURE)], capture_output=True, text=True)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {'functional_equal': True, 'latency_outcome': 'slower'}


def test_functional_failure_is_independent_of_faster_timing():
    value = receipt()
    value['cases'][0]['candidate_sha256'] = 'd' * 64
    value['cases'][0]['equal'] = False
    value['timing'].update(candidate_ns=90, outcome='faster')
    assert validate(value) == {'functional_equal': False, 'latency_outcome': 'faster'}


@pytest.mark.parametrize('mutation', [
    lambda r: r['cases'][0].update(candidate_sha256='d' * 64),
    lambda r: r['timing'].update(outcome='faster'),
    lambda r: r['timing'].update(candidate_ns=True),
    lambda r: r.update(ir_sha256='bad'),
    lambda r: r['cases'].append(copy.deepcopy(r['cases'][0])),
    lambda r: r.update(extra='unexpected'),
])
def test_invalid_declarations(mutation):
    value = receipt()
    mutation(value)
    with pytest.raises(ValueError):
        validate(value)


def test_duplicate_json_key_rejected_by_entry_point(tmp_path):
    path = tmp_path / 'receipt.json'
    path.write_text('{"format":"a","format":"b"}')
    result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.ir_receipt', str(path)], capture_output=True, text=True)
    assert result.returncode == 1
    assert 'duplicate JSON key' in result.stderr
