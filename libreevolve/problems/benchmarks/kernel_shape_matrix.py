"""Small CPU-only matmul shape checks, independent of device execution.

Inputs are binary64 Python floats (binary fractions), with NaN in every padded
operand cell. The oracle uses an untiled dot product and ``math.fsum``. Valid
outputs use absolute and relative tolerances of 1e-12 for binary64 arithmetic;
this fixture does not model lower precision accumulation or accelerator rules.
A candidate receives a Case and returns exactly m rows of n finite numbers.
The grid is ceil(m/bm) by ceil(n/bn), with tile (i,j) mapping to output
coordinates (i*bm+row, j*bn+column); k is tiled separately in blocks of bk.
"""

from dataclasses import dataclass
import math
import platform
import sys
from typing import Callable


@dataclass(frozen=True)
class Case:
    id: str
    m: int
    n: int
    k: int
    bm: int
    bn: int
    bk: int
    a: tuple[tuple[float, ...], ...]
    b: tuple[tuple[float, ...], ...]


def cases() -> tuple[Case, ...]:
    """Return the four output quadrants crossed with both K remainders."""
    result = []
    for m in (4, 5):
        for n in (6, 7):
            for k in (4, 5):
                # An extra poisoned tile also exposes reads past divisible edges.
                pm, pn, pk = (m // 2 + 1) * 2, (n // 3 + 1) * 3, (k // 2 + 1) * 2
                a = tuple(
                    tuple(
                        ((i * 7 + p * 3) % 13 - 6) / 4
                        if i < m and p < k else math.nan
                        for p in range(pk)
                    )
                    for i in range(pm)
                )
                b = tuple(
                    tuple(
                        ((p * 5 + j * 2) % 11 - 5) / 4
                        if p < k and j < n else math.nan
                        for j in range(pn)
                    )
                    for p in range(pk)
                )
                result.append(Case(f'm{m}_n{n}_k{k}', m, n, k, 2, 3, 2, a, b))
    return tuple(result)


def masked_matmul(c: Case) -> list[list[float]]:
    """Reference candidate illustrating explicit output and contraction masks."""
    out = [[0.0] * c.n for _ in range(c.m)]
    for mi in range(0, c.m, c.bm):
        for nj in range(0, c.n, c.bn):
            for kk in range(0, c.k, c.bk):
                for i in range(mi, min(mi + c.bm, c.m)):
                    for j in range(nj, min(nj + c.bn, c.n)):
                        for p in range(kk, min(kk + c.bk, c.k)):
                            out[i][j] += c.a[i][p] * c.b[p][j]
    return out


def mutants() -> dict[str, Callable[[Case], list[list[float]]]]:
    """Broken controls: changed cell, padding read and dropped K tail."""
    def changed(c: Case) -> list[list[float]]:
        out = masked_matmul(c)
        out[0][0] += 1
        return out

    def leak(c: Case) -> list[list[float]]:
        out = masked_matmul(c)
        out[-1][-1] += c.a[c.m][0]
        return out

    def truncated(c: Case) -> list[list[float]]:
        return [
            [sum(c.a[i][p] * c.b[p][j] for p in range(c.k - c.k % c.bk))
             for j in range(c.n)]
            for i in range(c.m)
        ]

    return {'changed_cell': changed, 'padding_leak': leak, 'dropped_k_tail': truncated}


def run_matrix(candidate: Callable, *, max_failures: int = 8) -> dict:
    """Run all cases; failure details are bounded and JSON-safe."""
    if not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 1:
        raise ValueError('max_failures must be a positive integer')
    records = []
    for c in cases():
        failures: list[dict] = []
        count = 0

        def fail(reason: str, **details: object) -> None:
            nonlocal count
            count += 1
            if len(failures) < max_failures:
                failures.append({'reason': reason, **details})

        try:
            output = candidate(c)
            if len(output) != c.m or any(len(row) != c.n for row in output):
                fail('shape')
            else:
                for i in range(c.m):
                    for j in range(c.n):
                        value = output[i][j]
                        try:
                            finite = (not isinstance(value, bool)
                                      and isinstance(value, (int, float))
                                      and math.isfinite(value))
                        except OverflowError:
                            finite = False
                        if not finite:
                            fail('nonfinite', row=i, column=j)
                            continue
                        expected = math.fsum(c.a[i][p] * c.b[p][j] for p in range(c.k))
                        if not math.isclose(value, expected, rel_tol=1e-12, abs_tol=1e-12):
                            fail('mismatch', row=i, column=j,
                                 expected=expected, actual=value)
        except Exception:
            fail('candidate_error')
        records.append({
            'id': c.id, 'operation': 'matmul', 'shape': [c.m, c.n, c.k],
            'block': [c.bm, c.bn, c.bk],
            'grid': [(c.m + c.bm - 1) // c.bm, (c.n + c.bn - 1) // c.bn],
            'dtype': 'float64', 'rtol': 1e-12, 'atol': 1e-12,
            'passed': count == 0, 'failure_count': count, 'failures': failures,
        })
    return {
        'schema': 'libreevolve.kernel_shape_matrix_report.v1',
        'backend': 'python-cpu', 'hardware': platform.machine(),
        'python': platform.python_version(), 'implementation': sys.implementation.name,
        'passed': all(r['passed'] for r in records), 'cases': records,
    }


def _coverage_summary(records: list[dict]) -> dict:
    """Summarize output-edge and independent K-tail coverage for case records."""
    if not isinstance(records, (list, tuple)):
        raise ValueError('records must be a list or tuple')

    labels = ('even', 'partial')
    combinations = {
        (m, n, k): {'m': m, 'n': n, 'k': k, 'attempted': 0, 'passed': 0,
                    'failing_case_ids': []}
        for m in labels for n in labels for k in labels
    }
    quadrants = set()
    seen_ids = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError('each record must be a dictionary')
        case_id = record.get('id')
        if not isinstance(case_id, str) or not case_id:
            raise ValueError('case IDs must be non-empty strings')
        if case_id in seen_ids:
            raise ValueError(f'duplicate case ID: {case_id}')
        seen_ids.add(case_id)

        shape, block = record.get('shape'), record.get('block')
        for name, triple in (('shape', shape), ('block', block)):
            if (not isinstance(triple, (list, tuple)) or len(triple) != 3
                    or any(not isinstance(value, int) or isinstance(value, bool)
                           or value <= 0 for value in triple)):
                raise ValueError(f'{name} must contain three positive integers')
        passed = record.get('passed')
        if not isinstance(passed, bool):
            raise ValueError('passed must be a boolean')

        m, n, k = (dimension % tile == 0 for dimension, tile in zip(shape, block))
        key = tuple('even' if divisible else 'partial' for divisible in (m, n, k))
        combinations[key]['attempted'] += 1
        if passed:
            combinations[key]['passed'] += 1
        else:
            combinations[key]['failing_case_ids'].append(case_id)
        quadrants.add('/'.join(key[:2]))

    ordered_quadrants = [f'{m}/{n}' for m in labels for n in labels]
    ordered_combinations = list(combinations.values())
    for combination in ordered_combinations:
        combination['failing_case_ids'].sort()
    covered = [quadrant for quadrant in ordered_quadrants if quadrant in quadrants]
    return {
        'complete_quadrant_coverage': len(covered) == len(ordered_quadrants),
        'covered_quadrants': covered,
        'complete_combination_coverage': all(
            combination['attempted'] > 0 for combination in ordered_combinations
        ),
        'combinations': ordered_combinations,
    }
