import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

from libreevolve.tools.budget_comparability import validate

PATH = Path('docs/research/2506.13131/budget-comparability/fictional.json')


class BudgetComparabilityTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(PATH.read_text())

    def test_entry_point_and_zero(self):
        result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.budget_comparability', str(PATH)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {'cost': 'unavailable', 'time': 'comparable', 'quality': 'comparable'})
        self.assertEqual(self.data['arms'][0]['metrics']['time']['value'], 0)

    def test_incompatible_and_unknown(self):
        for key, value, expected in [('unit', 'other', 'unit_mismatch'), ('evidence_tier', 'other', 'evidence_tier_mismatch')]:
            data = copy.deepcopy(self.data)
            data['arms'][1]['metrics']['quality'][key] = value
            self.assertEqual(validate(data)['quality'], expected)
        self.data['arms'][0]['metrics']['time'].update(status='unknown', value=None)
        self.assertEqual(validate(self.data)['time'], 'unavailable')

    def test_invalid_observations(self):
        for update in ({'status': 'unknown', 'value': 0}, {'status': 'measured', 'value': None}, {'value': True}, {'value': float('nan')}, {'value': -1}, {'unit': ''}, {'status': 'unpriced'}):
            data = copy.deepcopy(self.data)
            data['arms'][0]['metrics']['time'].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate(data)

    def test_duplicate_json_rejected_by_cli(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bad.json'
            path.write_text('{"kind": "a", "kind": "b"}')
            result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.budget_comparability', str(path)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
