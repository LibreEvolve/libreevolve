#!/usr/bin/env python3
"""Validate a small, offline evidence graph: python validate.py graph.json."""
from ipaddress import IPv6Address
import json
import re
import sys
from urllib.parse import urlparse

import idna

KINDS = {'source', 'interpretation', 'requirement', 'work', 'validation'}
EDGES = {'interpretation': 'source', 'requirement': 'interpretation',
         'work': 'requirement', 'validation': 'work'}
USERINFO = re.compile(r"(?:[a-zA-Z0-9._~!$&'()*+,;=:-]|%[0-9a-fA-F]{2})*")
ID = re.compile(r'^[a-z][a-z0-9-]*$')


def valid_source_url(url):
    # urlparse silently strips tabs and line breaks, even inside a host.
    if not isinstance(url, str) or re.search(r'[\x00-\x1f\x7f]', url):
        return False
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if parsed.scheme != 'https' or not hostname or re.search(r'\s', parsed.netloc):
            return False
        if '\\' in parsed.netloc:
            return False
        if '@' in parsed.netloc:
            userinfo, host_port = parsed.netloc.rsplit('@', 1)
            if not USERINFO.fullmatch(userinfo):
                return False
        else:
            host_port = parsed.netloc
        parsed.port  # Access validates numeric form and range, when present.
        if host_port.endswith(':'):
            return False
        if host_port.startswith('['):
            if not re.fullmatch(r'\[[0-9a-fA-F:.]+\](?::[0-9]+)?', host_port):
                return False
            IPv6Address(hostname)
            return True
        # Nontransitional UTS #46 preserves ß and validates existing A-labels.
        idna.encode(hostname, uts46=True)
        return True
    except ValueError:
        return False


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
    relations = graph.get('relations', [])
    if not isinstance(relations, list):
        errors.append('relations must be an array')
    else:
        seen_pairs = set()
        for index, relation in enumerate(relations):
            if not isinstance(relation, dict):
                errors.append(f'relation {index}: expected object')
                continue
            kind = relation.get('kind')
            kind_valid = kind in ('duplicate', 'contradiction') if isinstance(kind, str) else False
            if not kind_valid:
                errors.append(f'relation {index}: invalid kind')
            endpoints = []
            for side in ('left', 'right'):
                ident = relation.get(side)
                valid = (isinstance(ident, str) and ID.fullmatch(ident) is not None
                         and ident in records and records[ident].get('kind') == 'interpretation')
                if not valid:
                    errors.append(f'relation {index}: invalid {side} interpretation')
                else:
                    endpoints.append(ident)
            disposition = relation.get('disposition')
            if not isinstance(disposition, str) or not disposition.strip():
                errors.append(f'relation {index}: disposition required')
            if len(endpoints) == 2:
                left, right = endpoints
                if left == right:
                    errors.append(f'relation {index}: self-link')
                elif kind_valid:
                    pair = (kind, *sorted((left, right)))
                    if pair in seen_pairs:
                        errors.append(f'relation {index}: repeated pair')
                    else:
                        seen_pairs.add(pair)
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
