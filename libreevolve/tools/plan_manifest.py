"""Validate an inert, fictional plan's declared fields and edges offline."""

import argparse
import json
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path


def _object(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f"{label} must contain exactly {', '.join(keys)}")


def _names(value, label):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError(f"{label} must be a list of nonempty strings")
    if len(value) != len(set(value)):
        raise ValueError(f"{label} contains duplicates")
    return set(value)


def validate(plan):
    """Reject malformed declarations, undeclared references, and parent cycles."""
    _object(plan, ('fields', 'nodes', 'views', 'edges'), 'plan')
    fields = _names(plan['fields'], 'fields')
    nodes = _names(plan['nodes'], 'nodes')
    if not isinstance(plan['views'], list) or not isinstance(plan['edges'], list):
        raise ValueError('views and edges must be lists')
    view_names = set()
    for view in plan['views']:
        _object(view, ('name', 'fields'), 'view')
        name = view['name']
        if not isinstance(name, str) or not name.strip() or name in view_names:
            raise ValueError('view names must be unique nonempty strings')
        view_names.add(name)
        if _names(view['fields'], 'view fields') - fields:
            raise ValueError(f'view {name!r} references undeclared fields')
    seen = set()
    parent_graph = TopologicalSorter()
    for edge in plan['edges']:
        _object(edge, ('kind', 'source', 'target'), 'edge')
        kind, source, target = edge['kind'], edge['source'], edge['target']
        if kind not in ('parent', 'blocks') or not isinstance(source, str) or not isinstance(target, str):
            raise ValueError('invalid edge')
        if source not in nodes or target not in nodes or source == target:
            raise ValueError('edge endpoints must be distinct declared nodes')
        key = (kind, source, target)
        if key in seen:
            raise ValueError('duplicate edge')
        seen.add(key)
        if kind == 'parent':
            parent_graph.add(source, target)
    try:
        parent_graph.prepare()
    except CycleError:
        raise ValueError('parent edges contain a cycle') from None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=_unique_pairs)
        validate(plan)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid plan: {exc}', file=sys.stderr)
        return 1
    print('valid fictional plan')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
