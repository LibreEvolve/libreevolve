#!/usr/bin/env python3
"""Validate a small, offline evidence graph: python validate.py graph.json."""
import json
import re
import sys
from urllib.parse import urlparse

KINDS = {'source', 'interpretation', 'requirement', 'work', 'validation'}
EDGES = {'interpretation': 'source', 'requirement': 'interpretation',
         'work': 'requirement', 'validation': 'work'}
ID = re.compile(r'^[a-z][a-z0-9-]*$')


def valid_source_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        parsed.port  # Access validates numeric form and range, when present.
    except ValueError:
        return False
    return parsed.scheme == 'https' and bool(hostname)


def validate(graph):
    errors = []
    if not isinstance(graph, dict) or not isinstance(graph.get('records'), list):
        return ['records must be an array']
    records = {}
    for n, record in enumerate(graph['records']):
        if not isinstance(record, dict):
            errors.append(f'record {n}: expected object')
            continue
        ident = record.get('id')
        if not isinstance(ident, str) or not ID.fullmatch(ident):
            errors.append(f'record {n}: invalid id')
            continue
        if ident in records:
            errors.append(f'{ident}: duplicate id')
            continue
        records[ident] = record
        kind = record.get('kind')
        if not isinstance(kind, str) or kind not in KINDS:
            errors.append(f'{ident}: invalid kind')
        if not isinstance(record.get('description'), str) or not record['description'].strip():
            errors.append(f'{ident}: description required')
        if kind == 'source':
            url = record.get('url')
            if not valid_source_url(url):
                errors.append(f'{ident}: HTTPS source URL required')
            for field in ('version', 'locator'):
                if not isinstance(record.get(field), str) or not record[field].strip():
                    errors.append(f'{ident}: {field} required')
        if kind == 'interpretation' and record.get('classification') not in ('documented', 'inference', 'proposed-experiment'):
            errors.append(f'{ident}: invalid classification')
        if kind == 'work' or kind == 'validation':
            ref = record.get('reference')
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f'{ident}: reference required')
    for ident, record in records.items():
        kind = record.get('kind')
        if isinstance(kind, str) and kind in EDGES:
            parent = record.get('parent')
            if not isinstance(parent, str) or parent not in records or records[parent].get('kind') != EDGES[kind]:
                errors.append(f'{ident}: parent must reference a {EDGES[kind]}')
    # Each promoted interpretation must lead all the way to a validation.
    for ident, record in records.items():
        if record.get('promoted') is True:
            if record.get('kind') != 'interpretation':
                errors.append(f'{ident}: only interpretations may be promoted')
                continue
            frontier = {ident}
            for kind in ('requirement', 'work', 'validation'):
                frontier = {key for key, child in records.items()
                            if child.get('kind') == kind and child.get('parent') in frontier}
                if not frontier:
                    errors.append(f'{ident}: promoted chain missing {kind}')
                    break
        elif 'promoted' in record and not isinstance(record['promoted'], bool):
            errors.append(f'{ident}: promoted must be boolean')
    return errors


def main():
    if len(sys.argv) != 2:
        print('usage: validate.py graph.json', file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], encoding='utf-8') as stream:
            errors = validate(json.load(stream))
    except (OSError, ValueError) as exc:
        print(f'input error: {exc}', file=sys.stderr)
        return 2
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print('valid evidence graph')
    return 0


if __name__ == '__main__':
    sys.exit(main())
