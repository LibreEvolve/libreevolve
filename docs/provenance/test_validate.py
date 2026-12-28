import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from urllib.parse import quote
from validate import validate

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

    def test_source_urls_are_validated_and_errors_keep_order(self):
        for url in ('https://[::1', 'https://user@', 'https://:443',
                    'https://example.org:abc/path', 'https://example.org:65536'):
            with self.subTest(url=url):
                source = self.graph['records'][0]
                source.update(url=url, description='', version='')
                expected = ['source-example: description required',
                            'source-example: HTTPS source URL required',
                            'source-example: version required']
                self.assertEqual(validate(self.graph), expected)
                result = self.run_graph(self.graph)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr.splitlines(), expected)

    def test_invalid_host_alone_rejects_graph(self):
        graph = self.graph
        for host in ('bad host.example', 'bad\thost.example', 'bad\\host.example',
                     'bad|host.example', 'bad..example', '-bad.example',
                     'bad%20host.example', '[2001:db8::1]extra', 'example.org:',
                     'bad.example\\@good.example', 'bad@user@good.example',
                     '☃.example', 'xn--n3h.example',
                     'bad%zz@good.example', 'xn--a.example', 'xn--.example'):
            with self.subTest(host=host):
                graph['records'][0]['url'] = f'https://{host}/paper'
                result = self.run_graph(graph)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr.splitlines(),
                                 ['source-example: HTTPS source URL required'])

    def test_versioned_https_urls_with_fragments_are_valid(self):
        userinfo = 'user:' + quote('pass@word')
        for url in ('https://example.org/paper/v2#section-1',
                    'https://[2001:db8::1]:443/v2#section-1',
                    'https://faß.de/v2#section-1',
                    'https://xn--fa-hia.de/v2#section-1',
                    f'https://{userinfo}@xn--bcher-kva.example/v2#section-1'):
            with self.subTest(url=url):
                self.graph['records'][0]['url'] = url
                self.assertEqual(validate(self.graph), [])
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
