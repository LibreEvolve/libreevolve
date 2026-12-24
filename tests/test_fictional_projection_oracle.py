"""Offline equivalence oracle for fictional records, not a runtime database test."""

import unittest


def _validate(rows):
    seen = set()
    for key, enabled, value in rows:
        if not isinstance(key, int) or isinstance(key, bool) or key in seen:
            raise ValueError("record keys must be unique integers")
        if type(enabled) is not bool or not isinstance(value, str):
            raise ValueError("invalid fictional record")
        seen.add(key)


def eager(rows):
    """Project every record first, then filter and order by key."""
    _validate(rows)
    projected = [(key, enabled, value.upper()) for key, enabled, value in rows]
    return [(key, value) for key, enabled, value in sorted(projected) if enabled]


def lazy(rows):
    """Filter and order first, then project only enabled records."""
    _validate(rows)
    return [(key, value.upper()) for key, enabled, value in sorted(rows) if enabled]


class FictionalProjectionOracleTest(unittest.TestCase):
    def test_expected_order_and_disabled_rows(self):
        rows = [(3, True, 'gamma'), (1, True, 'alpha'),
                (2, False, 'hidden'), (4, True, 'delta')]
        expected = [(1, 'ALPHA'), (3, 'GAMMA'), (4, 'DELTA')]
        self.assertEqual(eager(rows), expected)
        self.assertEqual(lazy(rows), expected)
        self.assertEqual(lazy(list(reversed(rows))), expected)

    def test_empty_and_all_disabled(self):
        for rows in ([], [(2, False, 'a'), (1, False, 'b')]):
            self.assertEqual(eager(rows), [])
            self.assertEqual(lazy(rows), [])

    def test_invalid_inputs_rejected_by_both_paths(self):
        for rows in ([(1, True, 'x'), (1, False, 'y')],
                     [(True, True, 'x')], [(1, 1, 'x')], [(1, True, None)]):
            for project in (eager, lazy):
                with self.subTest(rows=rows, project=project.__name__):
                    with self.assertRaises(ValueError):
                        project(rows)


if __name__ == '__main__':
    unittest.main()
