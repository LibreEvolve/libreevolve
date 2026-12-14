import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ReceiptTest(unittest.TestCase):
    def run_cli(self, raw):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'input.json'
            path.write_text(raw, encoding='utf-8')
            return subprocess.run([sys.executable, '-m', 'libreevolve.source_rights', str(path)], capture_output=True, text=True)

    def record(self):
        return {'id': 'fictional-1', 'edition': 'v1', 'authority': 'Fictional issuer',
                'scope': 'fictional text', 'license': 'fictional terms', 'statement': 'fictional statement locator',
                'rights': {'quote': 'stated', 'artifact': 'stated', 'derivative': 'stated'}}

    def test_receipt_and_unknown(self):
        row = self.record()
        raw = json.dumps([row])
        result = self.run_cli(raw)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)['records'][0]['unresolved_or_denied'])
        row['rights']['quote'] = 'unknown'
        result = self.run_cli(json.dumps([row]))
        self.assertTrue(json.loads(result.stdout)['records'][0]['unresolved_or_denied'])
        row['rights']['quote'] = 'denied'
        self.assertTrue(json.loads(self.run_cli(json.dumps([row])).stdout)['records'][0]['unresolved_or_denied'])
        self.assertNotEqual(json.loads(result.stdout)['input_sha256'], json.loads(self.run_cli(raw).stdout)['input_sha256'])

    def test_invalid_and_ambiguous(self):
        row = self.record()
        row['rights']['quote'] = 'permitted'
        self.assertNotEqual(self.run_cli(json.dumps([row])).returncode, 0)
        self.assertNotEqual(self.run_cli('[{"id":"a","id":"b"}]').returncode, 0)
        self.assertNotEqual(self.run_cli(json.dumps([self.record(), self.record()])).returncode, 0)


if __name__ == '__main__':
    unittest.main()
