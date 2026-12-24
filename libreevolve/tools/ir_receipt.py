"""Validate a fictional compiler IR format-and-timing receipt offline."""

import argparse
import json
import re
import sys
from pathlib import Path

_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _object(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f"{label} must contain exactly {', '.join(keys)}")


def _digest(value, label):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError(f"{label} must be a lowercase SHA-256 digest")


def validate(receipt):
    """Check the receipt's declarations, without accessing referenced artifacts."""
    _object(receipt, ('format', 'ir_sha256', 'toolchain_sha256', 'cases', 'timing'), 'receipt')
    if receipt['format'] != 'fictional-ir-receipt-v1':
        raise ValueError('unsupported format')
    _digest(receipt['ir_sha256'], 'ir_sha256')
    _digest(receipt['toolchain_sha256'], 'toolchain_sha256')
    cases = receipt['cases']
    if not isinstance(cases, list) or not cases:
        raise ValueError('cases must be a nonempty list')
    names = set()
    for case in cases:
        _object(case, ('id', 'reference_sha256', 'candidate_sha256', 'equal'), 'case')
        name = case['id']
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError('case IDs must be unique nonempty strings')
        names.add(name)
        _digest(case['reference_sha256'], 'reference_sha256')
        _digest(case['candidate_sha256'], 'candidate_sha256')
        if type(case['equal']) is not bool or case['equal'] != (case['reference_sha256'] == case['candidate_sha256']):
            raise ValueError('case equality does not match declared digests')
    timing = receipt['timing']
    _object(timing, ('baseline_ns', 'candidate_ns', 'outcome'), 'timing')
    baseline, candidate = timing['baseline_ns'], timing['candidate_ns']
    if any(type(n) is not int or n <= 0 for n in (baseline, candidate)):
        raise ValueError('timings must be positive integer nanoseconds')
    outcome = 'faster' if candidate < baseline else 'slower' if candidate > baseline else 'same'
    if timing['outcome'] != outcome:
        raise ValueError('timing outcome does not match declared durations')
    return {'functional_equal': all(c['equal'] for c in cases), 'latency_outcome': outcome}


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate JSON key: {key}')
        obj[key] = value
    return obj


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipt', type=Path)
    args = parser.parse_args(argv)
    try:
        receipt = json.loads(args.receipt.read_text(encoding='utf-8'), object_pairs_hook=_unique_pairs)
        result = validate(receipt)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid receipt: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
