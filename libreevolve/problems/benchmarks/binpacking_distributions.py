"""Opt-in offline bin-packing distribution comparison.

Generate separate training and reporting corpora with distinct seeds. Reporting
cases belong outside candidate workspaces, prompts, search feedback and stopping
decisions. This module does not run candidates or integrate with the search.
Ratios are bins used divided by the sum of per-case stronger lower bounds; they
are upper bounds on the empirical optimality ratio, not measured optima.
"""
from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Sequence

from .binpacking_control import HoldoutCase, MAX_HOLDOUT_SEED, verify_packing


def distribution_splits(
    training_seed: int, reporting_seed: int, *, cases_per_family: int = 8
) -> tuple[tuple[HoldoutCase, ...], tuple[HoldoutCase, ...]]:
    """Generate independent, reproducible corpora using distinct local seeds.

    Triplets are shuffled after construction; their known exact optimum is the
    number of triplets. Weibull samples use shape 1.5, scale 45 and clipping
    to [1, 120]. Uniform samples are integer-uniform over the same range.
    """
    for seed in (training_seed, reporting_seed):
        if type(seed) is not int or not 0 <= seed <= MAX_HOLDOUT_SEED:
            raise ValueError("seeds must be integers in [0, 2**63 - 1]")
    if training_seed == reporting_seed:
        raise ValueError("training and reporting seeds must differ")
    if type(cases_per_family) is not int or cases_per_family < 1:
        raise ValueError("cases_per_family must be a positive integer")

    def generate(seed: int) -> tuple[HoldoutCase, ...]:
        rng = random.Random(seed)
        capacity = 120
        cases = []
        for family in ("uniform", "weibull", "triplet"):
            for _ in range(cases_per_family):
                if family == "triplet":
                    items = []
                    for _ in range(rng.randint(3, 20)):
                        while True:
                            a, b = rng.randint(31, 59), rng.randint(31, 59)
                            c = capacity - a - b
                            if 31 <= c <= 59:
                                break
                        items.extend((a, b, c))
                    rng.shuffle(items)
                else:
                    count = rng.randint(9, 60)
                    if family == "uniform":
                        items = [rng.randint(1, capacity) for _ in range(count)]
                    else:
                        items = [max(1, min(capacity, round(rng.weibullvariate(45, 1.5))))
                                 for _ in range(count)]
                cases.append(HoldoutCase(tuple(items), capacity, family))
        return tuple(cases)

    return generate(training_seed), generate(reporting_seed)


def _validate_case(case: HoldoutCase) -> None:
    if (not isinstance(case, HoldoutCase) or type(case.capacity) is not int
            or case.capacity <= 0 or not isinstance(case.family, str)
            or not case.family or type(case.items) is not tuple
            or any(type(item) is not int or not 0 < item <= case.capacity
                   for item in case.items)):
        raise ValueError("invalid bin-packing case")


def volume_bound(case: HoldoutCase) -> int:
    """Return the integer volume (L1) lower bound."""
    _validate_case(case)
    return case.lower_bound_bins


def l2_bound(case: HoldoutCase) -> int:
    """Return the Martello-Toth L2 bound, including the volume bound.

    For each small-item threshold k, items larger than C-k cannot share a
    bin with items of size at least k. Other items larger than C/2 reserve
    one bin each; their spare space can absorb some of the small-item volume.
    Only distinct small item sizes need be considered as thresholds.
    """
    _validate_case(case)
    capacity = case.capacity
    answer = case.lower_bound_bins
    for k in {item for item in case.items if 2 * item <= capacity}:
        large = [item for item in case.items if 2 * item > capacity]
        blocked = sum(item > capacity - k for item in large)
        compatible = [item for item in large if item <= capacity - k]
        small_sum = sum(item for item in case.items if k <= item and 2 * item <= capacity)
        spare = sum(capacity - item for item in compatible)
        remaining = max(0, small_sum - spare)
        answer = max(answer, blocked + len(compatible) +
                     (remaining + capacity - 1) // capacity)
    # With no small items, each large item still requires its own bin.
    return max(answer, sum(2 * item > capacity for item in case.items))


def _fit(case: HoldoutCase, *, best: bool) -> list[list[int]]:
    _validate_case(case)
    bins: list[list[int]] = []
    loads: list[int] = []
    for item in case.items:
        choices = [i for i, load in enumerate(loads) if load + item <= case.capacity]
        if choices:
            index = min(choices, key=lambda i: case.capacity - loads[i] - item) if best else choices[0]
            bins[index].append(item)
            loads[index] += item
        else:
            bins.append([item])
            loads.append(item)
    return bins


def first_fit(case: HoldoutCase) -> list[list[int]]:
    """Pack in input order into the first bin with sufficient room."""
    return _fit(case, best=False)


def best_fit(case: HoldoutCase) -> list[list[int]]:
    """Pack in input order into the tightest fitting bin, breaking ties by age."""
    return _fit(case, best=True)


def compare_packings(cases: Sequence[HoldoutCase], packings: Sequence[object]) -> dict[str, dict[str, int | float]]:
    """Verify all packings, then return per-family totals and bins/bound ratios.

    Empty families are omitted. For a family of empty instances the ratio is
    defined as 1.0. No partial report is returned when a packing is invalid.
    """
    if len(cases) != len(packings):
        raise ValueError("one packing is required for each case")
    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"cases": 0, "bins": 0, "volume_bound": 0, "l2_bound": 0, "stronger_bound": 0}
    )
    for index, (case, packing) in enumerate(zip(cases, packings)):
        _validate_case(case)
        issue = verify_packing(packing, case)
        if issue is not None:
            raise ValueError(f"invalid packing at case {index}: {issue}")
        volume = volume_bound(case)
        l2 = l2_bound(case)
        entry = totals[case.family]
        entry["cases"] += 1
        entry["bins"] += len(packing)
        entry["volume_bound"] += volume
        entry["l2_bound"] += l2
        entry["stronger_bound"] += max(volume, l2)
    return {family: {**entry, "ratio": entry["bins"] / entry["stronger_bound"]
                     if entry["stronger_bound"] else 1.0}
            for family, entry in sorted(totals.items())}


def compare_against_baselines(
    cases: Sequence[HoldoutCase], packings: Sequence[object]
) -> dict[str, dict[str, int | float | dict[str, int | float]]]:
    """Compare supplied packings with first-fit and best-fit on one split.

    Family totals are aggregated before ratios are divided. Each strategy
    reports bins divided by the summed volume and L2 bounds. Relative ratios
    are supplied bins divided by the corresponding baseline's bins. Empty
    families have no bins or bound volume, so all their ratios are 1.0. All
    supplied packings are verified before a report is assembled.
    """
    if len(cases) != len(packings):
        raise ValueError("one packing is required for each case")

    supplied = compare_packings(cases, packings)
    first = compare_packings(cases, [first_fit(case) for case in cases])
    best = compare_packings(cases, [best_fit(case) for case in cases])

    def strategy_totals(
        totals: dict[str, int | float], volume: int, l2: int
    ) -> dict[str, int | float]:
        bins = totals["bins"]
        return {
            "bins": bins,
            "bins_to_volume": bins / volume if volume else 1.0,
            "bins_to_l2": bins / l2 if l2 else 1.0,
        }

    report: dict[str, dict[str, int | float | dict[str, int | float]]] = {}
    for family in sorted(supplied):
        supplied_totals = supplied[family]
        first_totals = first[family]
        best_totals = best[family]
        volume = supplied_totals["volume_bound"]
        l2 = supplied_totals["l2_bound"]
        supplied_bins = supplied_totals["bins"]
        first_bins = first_totals["bins"]
        best_bins = best_totals["bins"]
        report[family] = {
            "cases": supplied_totals["cases"],
            "volume_bound": volume,
            "l2_bound": l2,
            "first_fit": strategy_totals(first_totals, volume, l2),
            "best_fit": strategy_totals(best_totals, volume, l2),
            "supplied": strategy_totals(supplied_totals, volume, l2),
            "supplied_to_first_fit": supplied_bins / first_bins if first_bins else 1.0,
            "supplied_to_best_fit": supplied_bins / best_bins if best_bins else 1.0,
        }
    return report
