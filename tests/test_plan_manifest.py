"""Exercise the command against fictional, local-only declarations."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).parent / 'fixtures/plan_manifest/valid.json'


def run(path):
    return subprocess.run([sys.executable, '-m', 'libreevolve.tools.plan_manifest', str(path)],
                          capture_output=True, text=True)


class PlanManifestTest(unittest.TestCase):
    def test_valid_plan(self):
        result = run(FIXTURE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('valid fictional plan', result.stdout)

    def test_rejects_tampered_references_and_duplicates(self):
        plan = json.loads(FIXTURE.read_text())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            for mutate in (
                lambda p: p['views'][0]['fields'].append('unknown'),
                lambda p: p['edges'][0].update(target='unknown'),
                lambda p: p['edges'][0].update(kind='parent', target=p['edges'][0]['source']),
                lambda p: p['fields'].append('phase'),
                lambda p: p['edges'].append(p['edges'][0]),
                lambda p: p.update(extra='unexpected'),
            ):
                candidate = json.loads(json.dumps(plan))
                mutate(candidate)
                path.write_text(json.dumps(candidate))
                self.assertEqual(run(path).returncode, 1)
            path.write_text('{"fields": [], "fields": [], "nodes": [], "views": [], "edges": []}')
            self.assertEqual(run(path).returncode, 1)
            path.write_text('{')
            self.assertEqual(run(path).returncode, 1)

    def test_rejects_cyclic_parent_links(self):
        cases = (
            ('two-node cycle', [('a', 'b'), ('b', 'a')]),
            ('disconnected cycle', [('a', 'b'), ('c', 'd'), ('d', 'e'), ('e', 'c')]),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            for name, links in cases:
                nodes = sorted({node for link in links for node in link})
                edges = [
                    {'kind': 'parent', 'source': source, 'target': target}
                    for source, target in links
                ]
                for order, ordered_edges in (('original', edges), ('reversed', edges[::-1])):
                    with self.subTest(case=name, order=order):
                        plan = {'fields': [], 'nodes': nodes, 'views': [], 'edges': ordered_edges}
                        path.write_text(json.dumps(plan))
                        result = run(path)
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertEqual(result.stdout, '')
                        self.assertEqual(result.stderr, 'invalid plan: parent edges contain a cycle\n')

    def test_accepts_acyclic_parent_links(self):
        # The parent diamond shares an ancestor and the other branch has its own root.
        # The blocks edges form a cycle and also point opposite a parent edge.
        plan = {
            'fields': [],
            'nodes': ['leaf', 'left', 'right', 'root', 'other-leaf', 'other-root'],
            'views': [],
            'edges': [
                {'kind': 'parent', 'source': 'leaf', 'target': 'left'},
                {'kind': 'parent', 'source': 'leaf', 'target': 'right'},
                {'kind': 'parent', 'source': 'left', 'target': 'root'},
                {'kind': 'parent', 'source': 'right', 'target': 'root'},
                {'kind': 'parent', 'source': 'other-leaf', 'target': 'other-root'},
                {'kind': 'blocks', 'source': 'root', 'target': 'left'},
                {'kind': 'blocks', 'source': 'left', 'target': 'root'},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            path.write_text(json.dumps(plan))
            result = run(path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'valid fictional plan\n')
            self.assertEqual(result.stderr, '')


if __name__ == '__main__':
    unittest.main()
