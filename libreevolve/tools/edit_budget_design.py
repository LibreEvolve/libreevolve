"""Validate declarations for a fictional edit-strategy comparison."""
import argparse
import json
import sys
from pathlib import Path

from libreevolve.tools.comparison_design import unique

STRATEGIES = {'search_replace', 'full_code', 'adaptive'}
UNITS = {'model_calls', 'evaluator_calls'}


def validate(data):
    """Check equal declared seeds, model and separately unit-tagged budgets."""
    if not isinstance(data, dict) or set(data) != {'kind', 'arms'} or data['kind'] != 'fictional_edit_budget_v1':
        raise ValueError('invalid design')
    arms = data['arms']
    if not isinstance(arms, dict) or set(arms) != STRATEGIES:
        raise ValueError('expected exactly three edit strategies')
    reference = None
    for name, arm in arms.items():
        if not isinstance(arm, dict) or set(arm) != {'seeds', 'model', 'budget'}:
            raise ValueError(f'invalid fields: {name}')
        seeds, model, budget = arm['seeds'], arm['model'], arm['budget']
        if (not isinstance(seeds, list) or not seeds or
                any(type(s) is not int or s < 0 for s in seeds) or len(set(seeds)) != len(seeds)):
            raise ValueError('invalid seeds')
        if model != 'fictional_model':
            raise ValueError('invalid model')
        if (not isinstance(budget, dict) or set(budget) != UNITS or
                any(type(v) is not int or v <= 0 for v in budget.values())):
            raise ValueError('invalid budget units or amounts')
        declaration = (seeds, model, budget)
        if reference is None:
            reference = declaration
        elif declaration != reference:
            raise ValueError('unequal declarations')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        validate(json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=unique))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid design: {exc}', file=sys.stderr)
        return 1
    print('valid fictional edit-budget design')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
