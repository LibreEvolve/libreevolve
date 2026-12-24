import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

from libreevolve.tools.comparison_design import validate

PATH = Path('docs/research/2506.13131/comparison-design/fictional.json')


class ComparisonDesignTest(unittest.TestCase):
    def setUp(self):
        self.design = json.loads(PATH.read_text())

    def test_fixture_and_cli(self):
        validate(self.design)
        result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.comparison_design', str(PATH)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_unpaired_and_mixed_axes(self):
        for arm, key, value in [('no_context', 'seed', 8), ('loss_only', 'budget', 11),
                                ('no_meta_prompt', 'context', False), ('baseline', 'target', 'other'),
                                ('loss_only', 'meta_prompt', 1)]:
            broken = copy.deepcopy(self.design)
            broken['arms'][arm][key] = value
            with self.subTest(arm=arm, key=key), self.assertRaises(ValueError):
                validate(broken)

    def test_rejects_missing_arm_and_extra_content(self):
        del self.design['arms']['loss_only']
        with self.assertRaises(ValueError):
            validate(self.design)
        self.design = json.loads(PATH.read_text())
        self.design['prompt'] = 'unexpected'
        with self.assertRaises(ValueError):
            validate(self.design)

    def test_cli_rejects_duplicate_keys(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bad.json'
            path.write_text('{"kind":"a","kind":"b"}')
            result = subprocess.run([sys.executable, '-m', 'libreevolve.tools.comparison_design', str(path)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
