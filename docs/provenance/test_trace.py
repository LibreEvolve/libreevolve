import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote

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

    def test_malformed_source_urls_have_no_report(self):
        for url in ('https://[::1', 'https://user@', 'https://:443',
                    'https://example.org:abc', 'https://example.org:65536'):
            with self.subTest(url=url):
                graph = json.loads((HERE / 'example.json').read_text())
                graph['records'][0].update(url=url, version='')
                result = self.run_trace(graph)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr.splitlines(), [
                    'source-example: HTTPS source URL required',
                    'source-example: version required',
                ])

    def test_invalid_host_alone_rejects_graph(self):
        graph = json.loads((HERE / 'example.json').read_text())
        for host in ('bad host.example', 'bad\thost.example', 'bad\\host.example',
                     'bad|host.example', 'bad..example', '-bad.example',
                     'bad%20host.example', '[2001:db8::1]extra', 'example.org:',
                     'bad.example\\@good.example', 'bad@user@good.example',
                     '☃.example', 'xn--n3h.example',
                     'bad%zz@good.example', 'xn--a.example', 'xn--.example'):
            with self.subTest(host=host):
                graph['records'][0]['url'] = f'https://{host}/paper'
                result = self.run_trace(graph)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr.splitlines(),
                                 ['source-example: HTTPS source URL required'])

    def test_versioned_source_fragment_is_preserved(self):
        userinfo = 'user:' + quote('pass@word')
        graph = json.loads((HERE / 'example.json').read_text())
        for url in ('https://example.org/paper/v2#section-1',
                    'https://[2001:db8::1]:443/v2#section-1',
                    'https://faß.de/v2#section-1',
                    'https://xn--fa-hia.de/v2#section-1',
                    'https://bücher.example/v2#section-1',
                    f'https://{userinfo}@xn--bcher-kva.example/v2#section-1'):
            with self.subTest(url=url):
                graph['records'][0]['url'] = url
                result = self.run_trace(graph)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout)['paths'][0]['url'], url)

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
