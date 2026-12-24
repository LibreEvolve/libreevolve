import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from libreevolve.tools.result_declarations import validate

FIXTURE = Path(__file__).parent / 'fixtures/result_declarations/valid.json'


def declaration():
    return json.loads(FIXTURE.read_text())


class ResultDeclarationsTest(unittest.TestCase):
    def test_cli_accepts_fictional_fixture(self):
        result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.result_declarations', str(FIXTURE)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('unobserved', result.stdout)

    def test_rejects_inconsistent_or_observed(self):
        for field, value in [('task', 'other'), ('evaluator', 'other'), ('metric', 'other'), ('unit', 'other'), ('status', 'observed'), ('value', 1), ('name', 'alpha')]:
            with self.subTest(field=field):
                doc = declaration()
                doc['results'][1][field] = value
                with self.assertRaises(ValueError):
                    validate(doc)

    def test_rejects_bad_budget(self):
        for budget in [{'amount': 11, 'unit': 'fictional-credit'}, {'amount': 10, 'unit': 'other'}, {'amount': True, 'unit': 'fictional-credit'}, {'amount': float('nan'), 'unit': 'fictional-credit'}]:
            with self.subTest(budget=budget):
                doc = declaration()
                doc['results'][1]['budget'] = budget
                with self.assertRaises(ValueError):
                    validate(doc)

    def test_cli_rejects_duplicate_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'duplicate.json'
            path.write_text('{"version":1,"version":1,"results":[]}')
            result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.result_declarations', str(path)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('duplicate JSON key', result.stderr)


if __name__ == '__main__':
    unittest.main()
