#!/usr/bin/env python3
"""Emit deterministic source-to-validation paths from an evidence graph."""
import json
import sys

from validate import validate


def paths(graph):
    records = {record['id']: record for record in graph['records']}
    result = []
    for validation in sorted((r for r in records.values() if r['kind'] == 'validation'), key=lambda r: r['id']):
        chain = [validation]
        while chain[-1]['kind'] != 'source':
            chain.append(records[chain[-1]['parent']])
        chain.reverse()
        result.append({
            'source': chain[0]['id'], 'url': chain[0]['url'],
            'version': chain[0]['version'], 'locator': chain[0]['locator'],
            'interpretation': chain[1]['id'], 'classification': chain[1]['classification'],
            'promoted': chain[1].get('promoted', False),
            'requirement': chain[2]['id'], 'work': chain[3]['id'],
            'work_reference': chain[3]['reference'], 'validation': chain[4]['id'],
            'validation_reference': chain[4]['reference'],
        })
    return sorted(result, key=lambda p: (p['source'], p['interpretation'], p['requirement'], p['work'], p['validation']))


def main():
    if len(sys.argv) != 2:
        print('usage: trace.py graph.json', file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], encoding='utf-8') as stream:
            graph = json.load(stream)
    except (OSError, ValueError) as exc:
        print(f'input error: {exc}', file=sys.stderr)
        return 2
    errors = validate(graph)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print(json.dumps({'paths': paths(graph)}, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
