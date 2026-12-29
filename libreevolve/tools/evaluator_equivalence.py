"""Compare trusted synthetic evaluator callbacks; this is not verification authority.

Callbacks receive (Python source text, tuple of integer cases, seed) and return a
finite numeric score (larger is better), or None for an unavailable evaluation.
They are trusted code and run in-process. This module never executes source text,
loads saved runs, or changes process-global randomness. AST equality checks only
establish that the source edits preserve Python syntax trees, not that a callback
ignores source representation. Case permutation assumes order-independent scoring;
its applicability must be established by the caller for the chosen synthetic cases.
"""
from __future__ import annotations

import ast
import math
import random
import re
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from typing import Callable, Sequence

from libreevolve.tools.proxy_calibration import ScoreObservation, evaluate_proxy

REPORT_SCHEMA = 'libreevolve.evaluator_equivalence_report.v1'
# Python permits its integer-to-decimal limit to be set as low as 640 digits.
MAX_REPORT_INTEGER = 10 ** 640 - 1


@dataclass(frozen=True)
class Probe:
    """A caller-supplied trusted synthetic program and order-independent cases."""

    name: str
    source: str
    cases: tuple[int, ...]


Evaluator = Callable[[str, tuple[int, ...], int], int | float | None]


def _same_tree(source: str, original_tree: ast.Module) -> bool:
    """Compare syntax fields without formatting constants or visiting locations."""
    try:
        candidate = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return False

    pending: list[tuple[object, object]] = [(original_tree, candidate)]
    while pending:
        left, right = pending.pop()
        if type(left) is not type(right):
            return False
        if isinstance(left, ast.AST):
            pending.extend((value, getattr(right, name))
                           for name, value in ast.iter_fields(left))
        elif isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return False
            pending.extend(zip(left, right))
        elif left != right:
            return False
    return True


def _docstring_variant(source: str, tree: ast.Module) -> str | None:
    """Change one docstring's spelling, not its value or the surrounding code."""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if ast.get_docstring(node, clean=False) is None:
            continue
        statement = node.body[0]
        assert isinstance(statement, ast.Expr)
        literal = statement.value
        # AST columns are UTF-8 byte offsets. Append an adjacent empty literal
        # inside any surrounding parentheses, preserving even mixed line endings.
        line, col = literal.end_lineno, literal.end_col_offset
        if line is None or col is None:
            continue
        lines = source.encode('utf-8').splitlines(keepends=True)
        text = lines[line - 1]
        lines[line - 1] = text[:col] + b" ''" + text[col:]
        candidate = b''.join(lines).decode('utf-8')
        if _same_tree(candidate, tree):
            return candidate
    return None


def _evaluate(callback: Evaluator, source: str, cases: tuple[int, ...], seed: int) -> dict:
    try:
        value = callback(source, cases, seed)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {'status': 'failed', 'score': None, 'reason': 'missing_or_invalid_score'}
        if isinstance(value, float):
            value = float(value)
            if not math.isfinite(value):
                return {'status': 'failed', 'score': None, 'reason': 'missing_or_invalid_score'}
        else:
            value = int(value)
            if not -MAX_REPORT_INTEGER <= value <= MAX_REPORT_INTEGER:
                return {'status': 'failed', 'score': None, 'reason': 'missing_or_invalid_score'}
        return {'status': 'ok', 'score': value, 'reason': None}
    except Exception as exc:
        return {'status': 'failed', 'score': None, 'reason': type(exc).__name__}


def compare_evaluators(proxy: Evaluator, reference: Evaluator, probes: Sequence[Probe],
                       *, seed: int) -> dict:
    """Return a JSON-compatible report for a small, explicitly supplied probe set.

    Pass seed=config.seed to use the same run seed on every call. Exceptions and
    invalid scores are recorded as failures, never as score differences. Spearman
    rho and Kendall tau-b use complete baseline pairs only; undefined correlations
    are represented by None. The caller is responsible for callback isolation and
    case equivalence. The docstring check requires an existing Python docstring.
    Integer scores and seeds must have at most 640 decimal digits; larger scores
    fail evaluation and larger seeds are rejected before callbacks run.
    """
    if not callable(proxy) or not callable(reference) or type(seed) is not int:
        raise ValueError('callbacks and an integer seed are required')
    if not -MAX_REPORT_INTEGER <= seed <= MAX_REPORT_INTEGER:
        raise ValueError('seed exceeds the supported integer range')
    probes = tuple(probes)
    if not probes or len(probes) > 100:
        raise ValueError('provide between 1 and 100 probes')
    names = set()
    parsed = []
    for probe in probes:
        if (not isinstance(probe, Probe) or not isinstance(probe.name, str)
                or not probe.name or probe.name in names or not isinstance(probe.source, str)
                or not isinstance(probe.cases, tuple) or not probe.cases
                or any(type(case) is not int for case in probe.cases)):
            raise ValueError('invalid probe or duplicate name')
        try:
            parsed.append((probe, ast.parse(probe.source)))
        except (SyntaxError, ValueError, TypeError) as exc:
            raise ValueError('probe source must parse as Python') from exc
        names.add(probe.name)

    rng = random.Random(seed)
    checks = []
    baselines = []
    for probe, original_tree in parsed:
        normalized = probe.source.replace('\r\n', '\n').replace('\r', '\n')
        line_endings = normalized if '\r' in probe.source else normalized.replace('\n', '\r\n')
        final_newline = re.search(r'(?:\r\n|\r|\n)\Z', probe.source)
        end = final_newline.start() if final_newline else len(probe.source)
        comment = probe.source[:end] + '  # harmless' + probe.source[end:]
        variants = [('repeat', probe.source, probe.cases, True),
                    ('line_endings', line_endings, probe.cases,
                     _same_tree(line_endings, original_tree) and line_endings != probe.source),
                    ('comment', comment, probe.cases, _same_tree(comment, original_tree))]
        docstring = _docstring_variant(probe.source, original_tree)
        variants.append(('docstring', docstring or probe.source, probe.cases, docstring is not None))
        shuffled = list(probe.cases)
        rng.shuffle(shuffled)
        if tuple(shuffled) == probe.cases and len(set(shuffled)) > 1:
            shuffled = shuffled[1:] + shuffled[:1]
            while tuple(shuffled) == probe.cases:
                shuffled = shuffled[1:] + shuffled[:1]
        reordered = tuple(shuffled)
        variants.append(('case_order', probe.source, reordered,
                         reordered != probe.cases and Counter(reordered) == Counter(probe.cases)))
        row = {'probe': probe.name}
        for label, callback in (('proxy', proxy), ('reference', reference)):
            baseline = _evaluate(callback, probe.source, probe.cases, seed)
            row[label] = baseline
            for transformation, source, cases, applicable in variants:
                if not applicable:
                    checks.append({'probe': probe.name, 'evaluator': label,
                                   'transformation': transformation, 'status': 'skipped',
                                   'baseline': baseline, 'result': None})
                    continue
                result = _evaluate(callback, source, cases, seed)
                status = ('evaluation_failed' if baseline['status'] != 'ok' or result['status'] != 'ok'
                          else 'pass' if baseline['score'] == result['score'] else 'changed')
                checks.append({'probe': probe.name, 'evaluator': label,
                               'transformation': transformation, 'status': status,
                               'baseline': baseline, 'result': result})
        baselines.append(row)

    complete = [row for row in baselines if row['proxy']['status'] == row['reference']['status'] == 'ok']
    concordant = discordant = proxy_ties = reference_ties = 0
    inversions = []
    for a, b in combinations(complete, 2):
        p = (a['proxy']['score'] > b['proxy']['score']) - (a['proxy']['score'] < b['proxy']['score'])
        r = (a['reference']['score'] > b['reference']['score']) - (a['reference']['score'] < b['reference']['score'])
        if p == 0:
            proxy_ties += 1
        if r == 0:
            reference_ties += 1
        if p and r:
            if p == r:
                concordant += 1
            else:
                discordant += 1
                inversions.append({'probes': [a['probe'], b['probe']],
                                   'proxy_scores': [a['proxy']['score'], b['proxy']['score']],
                                   'reference_scores': [a['reference']['score'], b['reference']['score']]})
    total = len(complete) * (len(complete) - 1) // 2
    denominator = math.sqrt((total - proxy_ties) * (total - reference_ties))
    spearman = None
    if total:
        # Only the tie-aware correlation is relevant here, not recall or a gate.
        spearman = evaluate_proxy(
            [ScoreObservation(str(i), row['proxy']['score']) for i, row in enumerate(complete)],
            [ScoreObservation(str(i), row['reference']['score']) for i, row in enumerate(complete)],
            k=1, threshold=0,
        ).spearman
    return {'schema': REPORT_SCHEMA, 'seed': seed, 'baselines': baselines, 'checks': checks,
            'rank': {'comparable_probes': len(complete), 'comparable_pairs': total,
                     'concordant': concordant, 'discordant': discordant,
                     'proxy_ties': proxy_ties, 'reference_ties': reference_ties,
                     'spearman_rho': spearman,
                     'kendall_tau_b': (concordant - discordant) / denominator if denominator else None,
                     'inversions': inversions}}
