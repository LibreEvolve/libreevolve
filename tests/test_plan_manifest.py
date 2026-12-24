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


if __name__ == '__main__':
    unittest.main()
