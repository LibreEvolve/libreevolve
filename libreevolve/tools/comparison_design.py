"""Validate a fictional, inert one-factor comparison design."""
import argparse
import json
import sys
from pathlib import Path

AXES = {
    'baseline': {'context': True, 'meta_prompt': True, 'scope': 'full'},
    'no_context': {'context': False, 'meta_prompt': True, 'scope': 'full'},
    'no_meta_prompt': {'context': True, 'meta_prompt': False, 'scope': 'full'},
    'loss_only': {'context': True, 'meta_prompt': True, 'scope': 'loss_only'},
}


def validate(data):
    """Check declared pairing only; no execution or authenticity is implied."""
    if not isinstance(data, dict) or set(data) != {'kind', 'seed', 'target', 'budget', 'arms'}:
        raise ValueError('unexpected design fields')
    if data['kind'] != 'fictional_comparison_design_v1':
        raise ValueError('expected fictional design')
    if type(data['seed']) is not int or data['seed'] < 0:
        raise ValueError('seed must be a nonnegative integer')
    if data['target'] != 'fictional_target' or type(data['budget']) is not int or data['budget'] <= 0:
        raise ValueError('invalid fictional target or budget')
    arms = data['arms']
    if not isinstance(arms, dict) or set(arms) != set(AXES):
        raise ValueError('expected all four distinct arms')
    for name, axes in AXES.items():
        arm = arms[name]
        if not isinstance(arm, dict) or set(arm) != {'context', 'meta_prompt', 'scope', 'seed', 'target', 'budget'}:
            raise ValueError(f'invalid fields in {name}')
        if any(type(arm[k]) is not type(v) or arm[k] != v for k, v in axes.items()):
            raise ValueError(f'invalid axes in {name}')
        for key in ('seed', 'target', 'budget'):
            if type(arm[key]) is not type(data[key]) or arm[key] != data[key]:
                raise ValueError(f'unpaired {key} in {name}')


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate key: {key}')
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        validate(json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=unique))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid design: {exc}', file=sys.stderr)
        return 1
    print('valid fictional comparison design')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
