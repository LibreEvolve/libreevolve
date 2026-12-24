import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from libreevolve.tools.model_comparison import validate

PATH = Path('docs/research/2506.13131/model-comparison/fictional.json')


class ModelComparisonTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(PATH.read_text())

    def test_fixture_through_cli(self):
        result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.model_comparison', str(PATH)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_mismatched_declarations(self):
        for name, key, value in [('fast_baseline', 'roles', ['fast', 'strong']),
                                 ('strong_baseline', 'roles', ['fast']),
                                 ('combination', 'budget', 11),
                                 ('combination', 'budget', True),
                                 ('fast_baseline', 'uncertainty', 0)]:
            data = copy.deepcopy(self.data)
            data['arms'][name][key] = value
            with self.subTest(name=name, key=key), self.assertRaises(ValueError):
                validate(data)
        del self.data['arms']['strong_baseline']
        with self.assertRaises(ValueError):
            validate(self.data)

    def test_cli_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bad.json'
            path.write_text('{"kind":"x","kind":"y"}')
            result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.model_comparison', str(path)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
