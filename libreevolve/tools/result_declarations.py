"""Check fictional, unobserved result declarations for comparability offline."""
import argparse
import json
import math
import sys
from pathlib import Path


def _object(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f'{label} must contain exactly {", ".join(keys)}')


def _text(value, label):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f'{label} must be a nonempty, trimmed string')


def validate(document):
    """Validate declarations only; this does not establish measured results."""
    _object(document, ('version', 'results'), 'document')
    if type(document['version']) is not int or document['version'] != 1:
        raise ValueError('unsupported version')
    results = document['results']
    if not isinstance(results, list) or len(results) < 2:
        raise ValueError('at least two declarations are required')
    names = set()
    reference = None
    for result in results:
        _object(result, ('name', 'status', 'value', 'task', 'evaluator', 'budget', 'metric', 'unit'), 'result')
        for key in ('name', 'task', 'evaluator', 'metric', 'unit'):
            _text(result[key], key)
        if result['name'] in names:
            raise ValueError('duplicate result name')
        names.add(result['name'])
        if result['status'] != 'unobserved' or result['value'] is not None:
            raise ValueError('only unobserved results with null values are allowed')
        budget = result['budget']
        _object(budget, ('amount', 'unit'), 'budget')
        _text(budget['unit'], 'budget unit')
        amount = budget['amount']
        if type(amount) not in (int, float) or not math.isfinite(amount) or amount <= 0:
            raise ValueError('budget amount must be finite and positive')
        comparable = (result['task'], result['evaluator'], amount, budget['unit'], result['metric'], result['unit'])
        if reference is None:
            reference = comparable
        elif comparable != reference:
            raise ValueError('task, evaluator, budget, metric and unit must match')


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    args = parser.parse_args(argv)
    try:
        validate(json.loads(args.path.read_text(encoding='utf-8'), object_pairs_hook=_pairs))
    except (OSError, UnicodeError, ValueError, OverflowError) as exc:
        print(f'invalid declaration: {exc}', file=sys.stderr)
        return 1
    print('valid unobserved fictional declarations')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
