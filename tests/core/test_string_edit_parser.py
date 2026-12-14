import unittest

from libreevolve.core.string_edit_parser import MatchInterval, parse_string_edits


def block(search, replacement):
    return f'<<<SEARCH\n{search}\n===\n{replacement}\n>>>REPLACE'


class StringEditParserTests(unittest.TestCase):
    def test_exact_intervals_and_empty_replacement(self):
        text = 'alpha beta gamma'
        payload = block('alpha', 'A') + '\n' + block('gamma', '')
        self.assertEqual(parse_string_edits(text, payload), (
            MatchInterval(0, 5, 'A'), MatchInterval(11, 16, '')))
        self.assertEqual(text, 'alpha beta gamma')

    def test_canonical_multiline(self):
        payload = '<<<<<<< SEARCH\na\nb\n=======\nx\ny\n>>>>>>> REPLACE\n'
        self.assertEqual(parse_string_edits('!a\nb!', payload),
                         (MatchInterval(1, 4, 'x\ny'),))

    def test_missing_duplicate_and_overlapping_matches_fail(self):
        for source, payload in [
            ('abc', block('z', 'x')), ('ababa', block('aba', 'x')),
            ('abc', block('ab', 'x') + '\n' + block('bc', 'y')),
            ('abc', block('', 'x')),
            ('abc', block('abc', 'x') + '\n' + block('z', 'y')),
        ]:
            with self.subTest(source=source, payload=payload):
                with self.assertRaises(ValueError):
                    parse_string_edits(source, payload)

    def test_invalid_structure_rejected(self):
        for payload in ['', 'junk', block('a', 'x') + '\njunk',
                        '<<<SEARCH\na\n=======\nx\n>>>REPLACE',
                        '<<<SEARCH\na\n===\nx',
                        '<<<SEARCH\na\n===\nx\n>>>>>>> REPLACE',
                        block('a', 'x') + '\n\n']:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    parse_string_edits('a', payload)


if __name__ == '__main__':
    unittest.main()
