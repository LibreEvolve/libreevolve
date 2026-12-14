"""Check comparability of fictional cost, time and quality observations offline.

This validates declarations, not measurement accuracy or a spending decision.
"""
import argparse
import json
import math
import sys
from pathlib import Path

METRICS = ('cost', 'time', 'quality')


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate key: {key}')
        result[key] = value
    return result


def validate(data):
    """Return per-metric comparability, preserving missing and zero values."""
    if not isinstance(data, dict) or set(data) != {'kind', 'arms'} or data['kind'] != 'fictional_budget_comparison_v1':
        raise ValueError('invalid fictional comparison')
    arms = data['arms']
    if not isinstance(arms, list) or len(arms) != 2:
        raise ValueError('exactly two arms required')
    for arm in arms:
        if not isinstance(arm, dict) or set(arm) != {'name', 'metrics'} or not isinstance(arm['name'], str) or not arm['name'].strip():
            raise ValueError('invalid arm')
        metrics = arm['metrics']
        if not isinstance(metrics, dict) or set(metrics) != set(METRICS):
            raise ValueError('all metrics required')
        for metric in METRICS:
            obs = metrics[metric]
            if not isinstance(obs, dict) or set(obs) != {'status', 'value', 'unit', 'evidence_tier'}:
                raise ValueError('invalid observation fields')
            if obs['status'] not in ('measured', 'unknown', 'unpriced') or (obs['status'] == 'unpriced' and metric != 'cost'):
                raise ValueError('invalid status')
            if any(not isinstance(obs[k], str) or not obs[k].strip() for k in ('unit', 'evidence_tier')):
                raise ValueError('unit and evidence tier required')
            value = obs['value']
            if obs['status'] == 'measured':
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError('measured value must be finite and nonnegative')
            elif value is not None:
                raise ValueError('unknown or unpriced value must be null')
    if arms[0]['name'] == arms[1]['name']:
        raise ValueError('arm names must differ')
    result = {}
    for metric in METRICS:
        a, b = (arm['metrics'][metric] for arm in arms)
        if a['status'] != 'measured' or b['status'] != 'measured':
            result[metric] = 'unavailable'
        elif a['unit'] != b['unit']:
            result[metric] = 'unit_mismatch'
        elif a['evidence_tier'] != b['evidence_tier']:
            result[metric] = 'evidence_tier_mismatch'
        else:
            result[metric] = 'comparable'
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=unique)
        result = validate(data)
    except (OSError, UnicodeError, ValueError, OverflowError) as exc:
        print(f'invalid comparison: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
