"""Offline, elapsed-time-bounded circle-packing comparator.

``run_circle_packing`` returns JSON-compatible run rows keyed by arm and seed,
using the ablation runner's ``best_public_score`` convention. Each start is a
seeded perturbation of the bundled 26-circle seed after the first start. The elapsed budget
covers all starts and verification after the solver imports; it is cooperative,
not a hard process timeout. A native solver call or verification can overrun it.
SCIP is reported as unavailable or not run: this module does not implement a
SCIP model. No model providers are called.
"""
from __future__ import annotations

import importlib.util
import math
import time
from typing import Callable

from libreevolve.problems.examples.circle_packing import validate
from libreevolve.problems.examples.circle_packing.initial_programs.seed import solve


class _Deadline(Exception):
    pass


def _scip_available() -> bool:
    return importlib.util.find_spec('pyscipopt') is not None


def run_circle_packing(*, seed: int, budget_seconds: float, max_starts: int,
                       maxiter: int = 200, clock: Callable[[], float] = time.monotonic) -> dict:
    """Run bounded SLSQP starts and return a table of independently verified scores.

    ``solver_results`` lists SLSQP success flags, status codes and messages in
    start order. An interrupted start without a result adds no entry. A failed
    result sets ``solver_failed`` but still undergoes verification and allows
    further starts. Exceptions stop the run with ``solver_failed``. A deadline
    takes precedence as ``budget_exhausted``. Only runs where all requested
    starts succeed are ``completed``. Only scores verified before
    the deadline count toward the incumbent.
    """
    if (type(seed) is not int or seed < 0 or type(max_starts) is not int
            or max_starts < 1 or type(maxiter) is not int or maxiter < 1
            or isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds) or budget_seconds <= 0):
        raise ValueError('invalid seed, budget, start count or iteration limit')

    # Solver imports are local so importing this module never loads SciPy.
    import numpy as np
    from scipy.optimize import minimize

    rng = np.random.default_rng(seed)
    start = clock()
    deadline = start + budget_seconds
    starts = 0
    solver_results = []
    best = None
    status = 'completed'

    def check_deadline():
        if clock() >= deadline:
            raise _Deadline

    def consider(vector):
        nonlocal best
        circles = [tuple(float(v) for v in triple) for triple in np.asarray(vector).reshape(-1, 3)]
        check_deadline()
        verdict = validate.verify(circles)
        check_deadline()
        if verdict['is_valid']:
            score = verdict['sum_radii']
            if best is None or score > best:
                best = score

    def objective(vector):
        check_deadline()
        return -np.sum(vector[2::3])

    def constraints(vector):
        check_deadline()
        circles = vector.reshape(-1, 3)
        x, y, r = circles.T
        i, j = np.triu_indices(len(circles), 1)
        return np.concatenate((x - r, 1 - x - r, y - r, 1 - y - r,
                               (x[i] - x[j]) ** 2 + (y[i] - y[j]) ** 2
                               - (r[i] + r[j]) ** 2))

    def callback(vector):
        check_deadline()
        consider(vector)
        check_deadline()

    try:
        for index in range(max_starts):
            check_deadline()
            initial_circles = np.asarray(solve(), dtype=float)[rng.permutation(validate.TARGET_CIRCLES)]
            if index:
                initial_circles[:, :2] += rng.uniform(-0.002, 0.002, (26, 2))
                initial_circles[:, 2] = 0.075
            initial = initial_circles.flatten()
            starts += 1
            consider(initial)
            check_deadline()
            result = minimize(objective, initial, method='SLSQP',
                              bounds=[(0.0, 1.0), (0.0, 1.0), (1e-12, 0.5)] * 26,
                              constraints=[{'type': 'ineq', 'fun': constraints}],
                              callback=callback, options={'maxiter': maxiter})
            solver_results.append({
                'success': bool(result.success),
                'status': int(result.status),
                'message': str(result.message),
            })
            if not result.success:
                status = 'solver_failed'
            check_deadline()
            consider(result.x)
            check_deadline()
    except _Deadline:
        status = 'budget_exhausted'
    except Exception:
        status = 'solver_failed'

    end = clock()
    if end >= deadline:
        status = 'budget_exhausted'
    elapsed = max(0.0, end - start)
    return {
        'kind': 'nlp_baseline_report_v1',
        'runs': [{'arm': 'scipy_slsqp', 'seed': seed, 'budget_seconds': budget_seconds,
                  'starts': starts, 'max_starts': max_starts, 'maxiter': maxiter,
                  'solver_results': solver_results,
                  'elapsed_seconds': elapsed, 'status': status, 'best_public_score': best}],
        'optional_scip': {'status': 'not_run' if _scip_available() else 'unavailable'},
    }
