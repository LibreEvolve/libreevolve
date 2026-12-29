"""CPU matmul plan validator and deterministic tile traffic model."""

from __future__ import annotations

import itertools
import math

import numpy as np

from libreevolve.problems.benchmarks.kernel_shape_matrix import cases as shape_cases, run_matrix

SHAPES = ((16, 16, 16), (13, 21, 7), (24, 11, 19), (17, 23, 8), (12, 12, 32))
ORDERS = ("mnk", "mkn", "nmk", "nkm", "kmn", "knm")
BYTES_PER_ELEMENT = 8  # CPU reference and modeled memory use float64.


def _extent(dimension: int, tile: int, index: int) -> int:
    return min(tile, dimension - index * tile)


def _validate_plan(plan: object) -> bool:
    if type(plan) not in (tuple, list) or len(plan) != 6:
        return False
    tm, tn, tk, rm, rn, order = plan
    return (
        all(type(value) is int and 1 <= value <= 64 for value in (tm, tn, tk, rm, rn))
        and rm <= tm and rn <= tn
        and type(order) is str and order in ORDERS
    )


def execute_plan(a: np.ndarray, b: np.ndarray, plan: tuple) -> tuple[np.ndarray, dict[str, int]]:
    """Execute a bounded blocked matmul and count element transfers.

    Loop order is the outer-to-inner order for output/reduction tile indices.
    SRAM counts each loaded A/B tile per register sub-block and two accumulator
    accesses per output element and reduction chunk. HBM models tile reuse for
    the operand whose reuse axis is inner to the reduction loop; output partials
    spill between reduction chunks unless K is the innermost loop.
    """
    if not _validate_plan(plan):
        raise ValueError("invalid plan")
    if (not isinstance(a, np.ndarray) or not isinstance(b, np.ndarray)
            or a.ndim != 2 or b.ndim != 2 or a.shape[1] != b.shape[0]):
        raise ValueError("incompatible matrices")
    tm, tn, tk, rm, rn, order = plan
    m, k = a.shape
    n = b.shape[1]
    out = np.zeros((m, n), dtype=np.float64)
    counts = {name: 0 for name in (
        "hbm_a_elements", "hbm_b_elements", "hbm_c_read_elements",
        "hbm_c_write_elements", "sram_elements",
    )}
    mi, nj, pk = (range(0, size, tile) for size, tile in ((m, tm), (n, tn), (k, tk)))
    ranges = {"m": mi, "n": nj, "k": pk}
    # Actual trusted execution follows the requested loop permutation.
    for indices in itertools.product(*(ranges[axis] for axis in order)):
        starts = dict(zip(order, indices, strict=True))
        i, j, p = starts["m"], starts["n"], starts["k"]
        mh, nh, kh = (_extent(size, tile, start // tile)
                      for size, tile, start in ((m, tm, i), (n, tn, j), (k, tk, p)))
        # Register blocks are the actual accumulator slices used for execution.
        for ri in range(i, i + mh, rm):
            rh = min(rm, i + mh - ri)
            for rj in range(j, j + nh, rn):
                rw = min(rn, j + nh - rj)
                out[ri:ri + rh, rj:rj + rw] += (
                    a[ri:ri + rh, p:p + kh] @ b[p:p + kh, rj:rj + rw]
                )
                counts["sram_elements"] += rh * kh + kh * rw + 2 * rh * rw

    mtiles, ntiles, ktiles = math.ceil(m / tm), math.ceil(n / tn), math.ceil(k / tk)
    # HBM operand tiles are reused only when the reuse axis is nested inside K.
    n_reuse = order.index("n") > order.index("k")
    m_reuse = order.index("m") > order.index("k")
    for ii in range(mtiles):
        mh = _extent(m, tm, ii)
        for jj in range(ntiles):
            nh = _extent(n, tn, jj)
            for pp in range(ktiles):
                kh = _extent(k, tk, pp)
                if not n_reuse or jj == 0:
                    counts["hbm_a_elements"] += mh * kh
                if not m_reuse or ii == 0:
                    counts["hbm_b_elements"] += kh * nh
    if order[-1] == "k":
        counts["hbm_c_write_elements"] = m * n
    else:
        counts["hbm_c_read_elements"] = m * n * max(0, ktiles - 1)
        counts["hbm_c_write_elements"] = m * n * ktiles
    counts["hbm_bytes"] = BYTES_PER_ELEMENT * sum(
        counts[key] for key in ("hbm_a_elements", "hbm_b_elements",
                                "hbm_c_read_elements", "hbm_c_write_elements")
    )
    counts["sram_bytes"] = BYTES_PER_ELEMENT * counts["sram_elements"]
    return out, counts


def _invalid(reason: str) -> dict:
    return {"is_valid": False, "efficiency": 0.0, "sram_bytes": 0, "hbm_bytes": 0,
            "outputs": {"reason": reason}}


def evaluate(code: str) -> dict:
    """Run candidate plan selection through independent shape and numeric checks."""
    namespace: dict = {"__name__": "_libreevolve_kernel_tiling_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        choose = namespace.get("choose_plan")
        if not callable(choose):
            return _invalid("missing_choose_plan")
        cases = shape_cases()
        shape_dims = [(case.m, case.n, case.k) for case in cases]
        dims = list(SHAPES) + shape_dims
        plans = [choose(m, n, k) for m, n, k in dims]
        if not all(_validate_plan(plan) for plan in plans):
            return _invalid("invalid_plan")
        benchmark_plans, harness_plans = plans[:len(SHAPES)], plans[len(SHAPES):]
    except BaseException as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")

    rng = np.random.default_rng(423)
    scores, traffic_records = [], []
    for (m, n, k), plan in zip(SHAPES, benchmark_plans, strict=True):
        a = rng.standard_normal((m, k))
        b = rng.standard_normal((k, n))
        expected = a @ b
        try:
            actual, traffic = execute_plan(a, b, plan)
        except Exception as error:
            return _invalid(f"evaluation_raised:{type(error).__name__}")
        if (actual.shape != (m, n) or not np.isfinite(actual).all()
                or not np.allclose(actual, expected, rtol=1e-5, atol=1e-5)):
            return _invalid("incorrect_product")
        ideal_hbm = BYTES_PER_ELEMENT * (m * k + k * n + m * n)
        scores.append(ideal_hbm / (traffic["hbm_bytes"] + traffic["sram_bytes"]))
        traffic_records.append(traffic)

    # The independent shape harness uses poisoned padded cells and math.fsum.
    shape_plans = iter(harness_plans)
    def shape_candidate(case):
        plan = next(shape_plans)
        aa = np.asarray([row[:case.k] for row in case.a[:case.m]], dtype=np.float64)
        bb = np.asarray([row[:case.n] for row in case.b[:case.k]], dtype=np.float64)
        result, _ = execute_plan(aa, bb, plan)
        return result.tolist()
    shape_report = run_matrix(shape_candidate)
    if not shape_report["passed"]:
        return _invalid("shape_harness_failed")
    return {
        "is_valid": True,
        "efficiency": sum(scores) / len(scores),
        "sram_bytes": sum(item["sram_bytes"] for item in traffic_records),
        "hbm_bytes": sum(item["hbm_bytes"] for item in traffic_records),
        "outputs": {"reason": None, "traffic": traffic_records},
    }
