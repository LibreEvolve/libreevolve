import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).parent


class TraceTests(unittest.TestCase):
    def run_trace(self, graph):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'graph.json'
            path.write_text(json.dumps(graph))
            return subprocess.run([sys.executable, str(HERE / 'trace.py'), str(path)], capture_output=True, text=True)

    def test_branching_and_order_independent(self):
        graph = json.loads((HERE / 'example.json').read_text())
        second = copy.deepcopy(graph['records'][-1])
        second['id'] = 'validation-another'
        second['reference'] = 'tests/another.py'
        graph['records'].append(second)
        first = self.run_trace(graph)
        graph['records'].reverse()
        self.assertEqual(first.stdout, self.run_trace(graph).stdout)
        self.assertEqual(first.returncode, 0)
        paths = json.loads(first.stdout)['paths']
        self.assertEqual([p['validation'] for p in paths], ['validation-another', 'validation-example'])
        self.assertEqual(paths[0]['locator'], 'section 1')
        self.assertEqual(paths[0]['work_reference'], 'https://example.org/issues/1')
        self.assertTrue(paths[0]['promoted'])

    def test_invalid_graph_has_no_report(self):
        graph = json.loads((HERE / 'example.json').read_text())
        graph['records'][-1]['parent'] = 'missing'
        result = self.run_trace(graph)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertIn('parent must reference', result.stderr)

    def test_unpromoted_incomplete_graph_has_no_paths(self):
        graph = json.loads((HERE / 'example.json').read_text())
        graph['records'] = graph['records'][:2]
        graph['records'][1]['promoted'] = False
        result = self.run_trace(graph)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {'paths': []})

    def test_bad_input(self):
        result = subprocess.run([sys.executable, str(HERE / 'trace.py'), '/nonexistent'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()
