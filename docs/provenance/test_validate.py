import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).parent


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.graph = json.loads((HERE / 'example.json').read_text())

    def run_graph(self, graph):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'graph.json'
            path.write_text(json.dumps(graph))
            return subprocess.run([sys.executable, str(HERE / 'validate.py'), str(path)], capture_output=True, text=True)

    def test_valid_fixture(self):
        self.assertEqual(self.run_graph(self.graph).returncode, 0)

    def test_duplicate_id_and_wrong_parent_rejected(self):
        self.graph['records'].append(copy.deepcopy(self.graph['records'][0]))
        self.graph['records'][2]['parent'] = 'source-example'
        result = self.run_graph(self.graph)
        self.assertEqual(result.returncode, 1)
        self.assertIn('duplicate id', result.stderr)
        self.assertIn('parent must reference a interpretation', result.stderr)

    def test_promoted_requires_validation(self):
        self.graph['records'].pop()
        result = self.run_graph(self.graph)
        self.assertEqual(result.returncode, 1)
        self.assertIn('missing validation', result.stderr)

    def test_non_string_kind_is_rejected_without_crashing(self):
        for kind in ([], {}):
            self.graph['records'][1]['kind'] = kind
            result = self.run_graph(self.graph)
            self.assertEqual(result.returncode, 1)
            self.assertIn('invalid kind', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_missing_locator_and_classification_rejected(self):
        self.graph['records'][0]['locator'] = ''
        self.graph['records'][1]['classification'] = 'fact'
        result = self.run_graph(self.graph)
        self.assertEqual(result.returncode, 1)
        self.assertIn('locator required', result.stderr)
        self.assertIn('invalid classification', result.stderr)


if __name__ == '__main__':
    unittest.main()
