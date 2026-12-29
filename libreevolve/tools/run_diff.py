"""Private, read-only structural comparison of two saved runs.

The returned mapping is JSON-compatible. Deltas are B minus A. Diff text is
best-effort redacted; it is still private run data, not a publication boundary.
"""
from __future__ import annotations

import ast
from collections import Counter
import difflib
import math
from pathlib import Path
import unicodedata

from libreevolve.core.proposal_lineage import RunLineage
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core.run_inspection import inspect_run


def _safe(text: str) -> str:
    text = redact_sensitive_text(text)
    return ''.join(
        char if char in '\n\t' or not unicodedata.category(char).startswith('C')
        else f'\\u{ord(char):04x}'
        for char in text
    )


def _ast_summary(left: str, right: str) -> dict | None:
    try:
        a, b = ast.parse(left), ast.parse(right)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    counts_a = Counter(type(node).__name__ for node in ast.walk(a))
    counts_b = Counter(type(node).__name__ for node in ast.walk(b))
    return {
        'changed': ast.dump(a, include_attributes=False) != ast.dump(b, include_attributes=False),
        'node_deltas': {name: counts_b[name] - counts_a[name]
                        for name in sorted(counts_a.keys() | counts_b.keys())
                        if counts_a[name] != counts_b[name]},
    }


def _depth(path: str | Path, program_id: str) -> dict:
    chain = RunLineage.from_run_dir(path).ancestry(program_id)
    missing = chain[0].parent_id
    return {'depth': len(chain) - 1 if missing is None else None,
            'missing_parent': _safe(missing) if missing is not None else None}


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def compare_runs(run_a: str | Path, run_b: str | Path, *, max_diff_chars: int = 16000) -> dict:
    """Compare selected workspaces, metrics, and parent depth without executing code.

    Each file's unified diff is bounded to ``max_diff_chars`` after redaction
    and control escaping. Missing or cyclic parent chains have unknown depth.
    """
    if isinstance(max_diff_chars, bool) or not isinstance(max_diff_chars, int) or max_diff_chars < 1:
        raise ValueError('max_diff_chars must be a positive integer')
    a, b = inspect_run(run_a), inspect_run(run_b)
    files_a = a.workspace[1] if a.workspace is not None else {'seed.py': a.best['code']}
    files_b = b.workspace[1] if b.workspace is not None else {'seed.py': b.best['code']}
    files = []
    for path in sorted(files_a.keys() | files_b.keys()):
        left, right = files_a.get(path), files_b.get(path)
        status = ('added' if left is None else 'removed' if right is None
                  else 'unchanged' if left == right else 'modified')
        display = _safe(path)
        diff = ''.join(difflib.unified_diff(
            _safe(left or '').splitlines(keepends=True),
            _safe(right or '').splitlines(keepends=True),
            fromfile='/dev/null' if left is None else 'a/' + display,
            tofile='/dev/null' if right is None else 'b/' + display,
        ))
        files.append({'path': display, 'status': status, 'diff': diff[:max_diff_chars],
                      'truncated': len(diff) > max_diff_chars,
                      'ast': _ast_summary(left, right) if path.endswith('.py')
                      and left is not None and right is not None else None})
    metrics = {}
    metrics_a, metrics_b = a.metrics or {}, b.metrics or {}
    for name in sorted(metrics_a.keys() & metrics_b.keys()):
        left, right = _finite(metrics_a[name]), _finite(metrics_b[name])
        if left is not None and right is not None and math.isfinite(right - left):
            metrics[name] = right - left
    return {'files': files, 'metrics': metrics,
            'lineage': {'a': _depth(run_a, a.best['id']), 'b': _depth(run_b, b.best['id'])}}
