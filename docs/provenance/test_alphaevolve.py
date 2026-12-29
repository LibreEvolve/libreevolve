"""Check declared evidence links without importing or executing referenced tests."""
import ast
import copy
import json
from pathlib import Path
import re
import unittest

from trace import paths
from validate import validate

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def reference_exists(reference):
    """Resolve a local pytest node ID by parsing its source, never importing it."""
    parts = reference.split('::')
    if len(parts) not in (2, 3) or not all(parts):
        return False
    relative = Path(parts[0])
    if relative.is_absolute() or '..' in relative.parts or not relative.parts or relative.parts[0] != 'tests':
        return False
    path = (ROOT / relative).resolve()
    if not path.is_relative_to(ROOT / 'tests') or path.suffix != '.py':
        return False
    try:
        nodes = ast.parse(path.read_text(encoding='utf-8')).body
    except (OSError, SyntaxError, UnicodeError):
        return False
    if len(parts) == 3:
        classes = [node for node in nodes if isinstance(node, ast.ClassDef) and node.name == parts[1]]
        if len(classes) != 1:
            return False
        nodes = classes[0].body
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name == parts[-1] and node.name.startswith('test_') for node in nodes)


class AlphaEvolveGraphTests(unittest.TestCase):
    def setUp(self):
        self.graph = json.loads((HERE / 'alphaevolve.json').read_text(encoding='utf-8'))

    def test_graph_and_expected_paths(self):
        self.assertEqual(validate(self.graph), [])
        result = paths(self.graph)
        self.assertEqual({p['interpretation'] for p in result}, {
            'interpretation-marked', 'interpretation-edits',
            'interpretation-stages', 'interpretation-retention',
        })
        for path in result:
            self.assertTrue(path['promoted'])
            self.assertEqual(path['version'], 'v1')
            self.assertRegex(path['work_reference'], r'^https://github\.com/LibreEvolve/libreevolve/issues/\d+$')
            self.assertTrue(reference_exists(path['validation_reference']), path)
        self.assertEqual({p['locator'] for p in result}, {'§2.1', '§2.3', '§2.4', '§2.5'})
        pending = {r['id'] for r in self.graph['records']
                   if r['kind'] == 'interpretation' and not r.get('promoted', False)}
        self.assertTrue({'interpretation-prompts', 'interpretation-controller'} <= pending)

    def test_broken_graph_reference_rejected(self):
        graph = copy.deepcopy(self.graph)
        next(r for r in graph['records'] if r['kind'] == 'validation')['parent'] = 'missing-work'
        self.assertTrue(any('parent must reference a work' in error for error in validate(graph)))

    def test_edit_boundary_evidence_is_traced(self):
        references = {p['validation_reference'] for p in paths(self.graph)
                      if p['work'] == 'work-edits'}
        self.assertTrue({
            'tests/core/test_line_ending_invariance.py::test_diff_mutation_round_trip_is_line_ending_invariant',
            'tests/core/test_evolve_block_skeleton.py::test_diff_spanning_a_block_boundary_fails_with_explicit_violation',
        } <= references)

    def test_broken_test_reference_rejected(self):
        self.assertFalse(reference_exists('tests/core/test_diff.py::test_missing'))
        self.assertFalse(reference_exists('../tests/core/test_diff.py::test_no_blocks'))
        self.assertFalse(reference_exists('.::test_no_blocks'))
        self.assertFalse(reference_exists('tests/core/test_diff.py::test_no_blocks::extra'))
        self.assertTrue(reference_exists('tests/core/test_diff.py::test_no_blocks'))


if __name__ == '__main__':
    unittest.main()
