import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools.edit_budget_design import validate

FIXTURE = Path('docs/research/2506.13131/edit-budget/fictional.json')


def design():
    return json.loads(FIXTURE.read_text())


def test_fixture_via_entry_point():
    result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.edit_budget_design', str(FIXTURE)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('change', [
    lambda d: d['arms']['adaptive']['budget'].update(evaluator_calls=21),
    lambda d: d['arms']['adaptive']['budget'].update(model_calls=20, evaluator_calls=10),
    lambda d: d['arms']['adaptive'].update(seeds=[3, 9]),
    lambda d: d['arms']['adaptive'].update(model='other'),
    lambda d: d['arms'].__setitem__('other', d['arms'].pop('adaptive')),
    lambda d: d['arms']['adaptive']['budget'].update(model_calls=True),
])
def test_rejects_unpaired_or_invalid_declarations(change):
    data = copy.deepcopy(design())
    change(data)
    with pytest.raises(ValueError):
        validate(data)


def test_duplicate_json_key_rejected(tmp_path):
    path = tmp_path / 'duplicate.json'
    path.write_text('{"kind":"fictional_edit_budget_v1","kind":"fictional_edit_budget_v1","arms":{}}')
    result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.edit_budget_design', str(path)], capture_output=True, text=True)
    assert result.returncode == 1
    assert 'duplicate key' in result.stderr
