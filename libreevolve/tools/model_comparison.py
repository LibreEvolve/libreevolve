"""Validate fictional declarations for model-combination comparisons offline."""
import argparse
import json
import sys
from pathlib import Path

from libreevolve.tools.comparison_design import unique


def validate(data):
    """Validate stated roles and budgets; this does not verify any execution."""
    if not isinstance(data, dict) or set(data) != {'kind', 'target', 'budget_unit', 'arms'}:
        raise ValueError('unexpected comparison fields')
    if data['kind'] != 'fictional_model_comparison_v1' or data['target'] != 'fictional_target':
        raise ValueError('expected fictional comparison and target')
    if data['budget_unit'] != 'fictional_calls':
        raise ValueError('expected fictional budget unit')
    arms = data['arms']
    expected = {'fast_baseline': ['fast'], 'strong_baseline': ['strong'],
                'combination': ['fast', 'strong']}
    if not isinstance(arms, dict) or set(arms) != set(expected):
        raise ValueError('expected both independent baselines and combination')
    budgets = []
    for name, roles in expected.items():
        arm = arms[name]
        if not isinstance(arm, dict) or set(arm) != {'roles', 'budget', 'uncertainty'}:
            raise ValueError(f'invalid fields in {name}')
        if arm['roles'] != roles:
            raise ValueError(f'invalid roles in {name}')
        budget = arm['budget']
        if type(budget) is not int or budget <= 0:
            raise ValueError(f'invalid budget in {name}')
        if arm['uncertainty'] != 'not_measured':
            raise ValueError(f'expected explicit unmeasured uncertainty in {name}')
        budgets.append(budget)
    if len(set(budgets)) != 1:
        raise ValueError('budgets must match')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        validate(json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=unique))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid comparison: {exc}', file=sys.stderr)
        return 1
    print('valid fictional model comparison declarations')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
