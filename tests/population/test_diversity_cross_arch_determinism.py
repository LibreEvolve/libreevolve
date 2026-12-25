"""Cross-platform determinism of the MAP-Elites diversity axis (#654).

The TF-IDF diversity coordinate is computed with scikit-learn/NumPy BLAS,
whose last bits differ between x86_64 and arm64. These offline tests simulate
that drift with ``math.nextafter`` and check that quantized values, cells and
snapshot digests do not move.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from fractions import Fraction

import numpy as np
import pytest

from libreevolve.population import map_elites
from libreevolve.population.map_elites import (
    DIVERSITY_QUANTIZATION_DECIMALS,
    DIVERSITY_QUANTIZATION_SCALE,
    NEUTRAL_DIVERSITY,
    MAPElites,
    QuantizedDiversity,
    quantize_diversity,
)
from libreevolve.population.program import Program

SCALE = DIVERSITY_QUANTIZATION_SCALE


def _ulp_neighbours(value: float, steps: int = 4) -> list[float]:
    out = [value]
    up = down = value
    for _ in range(steps):
        up = math.nextafter(up, math.inf)
        down = math.nextafter(down, -math.inf)
        out.extend([up, down])
    return out


def _digest(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- quantization rule -------------------------------------------------------


def test_declared_precision():
    assert DIVERSITY_QUANTIZATION_DECIMALS == 9
    assert SCALE == 10**9
    assert NEUTRAL_DIVERSITY == 0.5


@pytest.mark.parametrize("raw", [0.123456789012, 0.5, 0.731, 1e-12, 0.999999999])
def test_last_bit_neighbours_quantize_identically(raw):
    expected = quantize_diversity(raw)
    for value in _ulp_neighbours(raw):
        assert quantize_diversity(value) == expected
        assert quantize_diversity(value).value == expected.value


@pytest.mark.parametrize("bins", [1, 3, 7, 10, 100])
def test_bin_edges_are_stable_under_last_bit_drift(bins):
    # Every unit-interval bin edge k/bins, approached from both sides by a few
    # ULPs (the size of a BLAS drift), lands in the same, upper, bin.
    for k in range(1, bins):
        edge = k / bins
        cells = {quantize_diversity(v).bin(bins) for v in _ulp_neighbours(edge, 8)}
        assert cells == {k}, (bins, k, cells)


def test_edge_rule_half_unit_below_edge_joins_upper_bin():
    edge = Fraction(3, 10)
    just_inside = float(edge - Fraction(4, 10 * SCALE))  # 0.4 units below
    far_below = float(edge - Fraction(6, 10 * SCALE))  # 0.6 units below
    assert quantize_diversity(just_inside).bin(10) == 3
    assert quantize_diversity(just_inside).value == 0.3
    assert quantize_diversity(far_below).bin(10) == 2


def test_bins_away_from_edges_match_previous_rule():
    rng = random.Random(654)
    for _ in range(5000):
        raw = rng.random()
        bins = rng.choice([1, 2, 3, 5, 10, 16, 100])
        previous = max(0, min(bins - 1, int(raw * bins)))
        distance = min(abs(raw * bins - k) for k in range(bins + 1)) / bins
        if distance > 1.0 / SCALE:
            assert quantize_diversity(raw).bin(bins) == previous


def test_exact_integer_binning_where_float_multiplication_misses():
    # 0.29 * 100 == 28.999999999999996 in binary floating point.
    assert int(0.29 * 100) == 28
    assert quantize_diversity(0.29).bin(100) == 29


def test_rounding_is_half_to_even_on_exact_value():
    half_up = float(Fraction(1, SCALE) * Fraction(5, 2))  # 2.5 units (inexact)
    exact = Fraction(half_up) * SCALE
    assert quantize_diversity(half_up).units == round(exact)
    assert QuantizedDiversity(2).value == 2e-9


@pytest.mark.parametrize(
    ("raw", "units"),
    [
        (math.nan, SCALE // 2),
        (-math.nan, SCALE // 2),
        (math.inf, SCALE),
        (-math.inf, 0),
        (-0.0, 0),
        (0.0, 0),
        (-1e-300, 0),
        (1.5, SCALE),
        (1.0, SCALE),
        (np.float64(0.25), SCALE // 4),
        (1, SCALE),
    ],
)
def test_non_finite_and_signed_edge_cases(raw, units):
    quantized = quantize_diversity(raw)
    assert quantized.units == units
    assert math.copysign(1.0, quantized.value) == 1.0  # never -0.0


def test_top_value_maps_to_last_bin():
    assert quantize_diversity(1.0).bin(10) == 9
    assert quantize_diversity(math.inf).bin(1) == 0


@pytest.mark.parametrize("raw", [True, "0.5", None, [0.5]])
def test_rejects_non_real_input(raw):
    with pytest.raises(TypeError):
        quantize_diversity(raw)


@pytest.mark.parametrize("units", [-1, SCALE + 1, True, 1.0])
def test_quantized_diversity_rejects_out_of_grid_units(units):
    with pytest.raises(ValueError):
        QuantizedDiversity(units)


@pytest.mark.parametrize("bins", [0, True, 1.5])
def test_quantized_bin_rejects_invalid_bins(bins):
    with pytest.raises(ValueError):
        QuantizedDiversity(5).bin(bins)


# --- archive level -----------------------------------------------------------

CODES = [
    "def solve(xs):\n    return sorted(xs)\n",
    "def solve(xs):\n    xs.sort()\n    return xs\n",
    "def solve(items):\n    out = []\n    for x in items:\n        out.append(x)\n    return out\n",
    "import heapq\ndef solve(xs):\n    heapq.heapify(xs)\n    return [heapq.heappop(xs) for _ in range(len(xs))]\n",
    "def solve(xs):\n    return list(reversed(sorted(xs, reverse=True)))\n",
    "def pack(bins, items):\n    return first_fit_decreasing(bins, items)\n",
    "def pack(bins, items):\n    items = sorted(items)\n    return best_fit(bins, items)\n",
    "class Packer:\n    def run(self, items):\n        return [items]\n",
]


def _programs() -> list[Program]:
    return [
        Program(
            id=f"golden-{index}",
            code=code,
            fitness=0.1 + 0.1 * index,
            evaluation={"is_valid": True},
        )
        for index, code in enumerate(CODES)
    ]


def _build(bins: int = 10) -> tuple[MAPElites, list[dict]]:
    archive = MAPElites(bins=bins, elite_archive_size=4, rng=random.Random(654))
    events = [archive.add(program) for program in _programs()]
    return archive, events


def _event_view(events: list[dict]) -> list[dict]:
    return [
        {"program_id": e["program_id"], "cell": e["cell"], "descriptors": e["descriptors"]}
        for e in events
    ]


# Pinned once from this policy on Linux x86_64. Every float in the snapshot is
# either a quantized diversity value or plain IEEE arithmetic on declared
# inputs, so the raw snapshot digest needs no test-side rounding.
GOLDEN_SNAPSHOT_SHA256 = "558a20e6bcea83688aa982817296dc6454f55ea8fa1b7a806e9196043c6f94d2"  # pragma: allowlist secret
GOLDEN_EVENTS_SHA256 = "1df9a81048775ac3edf487325b6c24565aa59cbb8f286f9d5894da6512a4d8bf"  # pragma: allowlist secret


def test_diversity_descriptors_are_on_the_grid():
    archive, events = _build()
    for event in events:
        value = event["descriptors"]["diversity"]
        assert value == quantize_diversity(value).value
        units = round(Fraction(value) * SCALE)
        assert value == units / SCALE
    assert len({e["descriptors"]["diversity"] for e in events}) > 2


def test_golden_archive_digest_is_platform_independent():
    archive, events = _build()
    assert _digest(archive.state_snapshot()) == GOLDEN_SNAPSHOT_SHA256
    assert _digest(_event_view(events)) == GOLDEN_EVENTS_SHA256


@pytest.mark.parametrize("direction", [math.inf, -math.inf])
@pytest.mark.parametrize("steps", [1, 3])
def test_simulated_blas_last_bit_drift_keeps_cells_and_digest(
    monkeypatch, direction, steps
):
    baseline, baseline_events = _build()
    original = map_elites.cosine_similarity

    def drifting(a, b):
        sims = np.asarray(original(a, b), dtype=np.float64)
        for _ in range(steps):
            sims = np.nextafter(sims, direction)
        return sims

    monkeypatch.setattr(map_elites, "cosine_similarity", drifting)
    drifted, drifted_events = _build()

    assert _event_view(drifted_events) == _event_view(baseline_events)
    assert _digest(drifted.state_snapshot()) == _digest(baseline.state_snapshot())


def test_resume_round_trip_preserves_quantized_state():
    source, _ = _build()
    snapshot = source.state_snapshot()
    programs = {program.id: program for program in _programs()}

    restored = MAPElites(bins=10, elite_archive_size=4, rng=random.Random(654))
    restored.restore_state_snapshot(json.loads(json.dumps(snapshot)), programs)
    assert _digest(restored.state_snapshot()) == _digest(snapshot)

    extra = Program(
        id="golden-extra",
        code="def solve(xs):\n    return sorted(set(xs))\n",
        fitness=0.95,
        evaluation={"is_valid": True},
    )
    continued = source.add(extra)
    resumed = restored.add(
        Program(
            id=extra.id,
            code=extra.code,
            fitness=extra.fitness,
            evaluation=dict(extra.evaluation),
        )
    )
    assert continued["cell"] == resumed["cell"]
    assert continued["descriptors"] == resumed["descriptors"]
    assert _digest(source.state_snapshot()) == _digest(restored.state_snapshot())


def test_off_grid_edges_follow_nearest_grid_point():
    # 1/3 is not on the 1e-9 grid; its grid edge is 333333333 units.
    assert quantize_diversity(1 / 3).bin(3) == 1
    assert QuantizedDiversity(333_333_333).bin(3) == 1
    assert QuantizedDiversity(333_333_332).bin(3) == 0
    assert QuantizedDiversity(666_666_667).bin(3) == 2
    assert QuantizedDiversity(666_666_666).bin(3) == 1


@pytest.mark.parametrize("bins", [1, 2, 3, 6, 7, 9, 10, 11, 13, 64, 100, 333])
def test_bin_is_monotone_and_covers_every_cell(bins):
    edges = [map_elites._diversity_edge_units(k, bins) for k in range(1, bins)]
    for k, edge in enumerate(edges, start=1):
        assert QuantizedDiversity(edge).bin(bins) == k
        assert QuantizedDiversity(edge - 1).bin(bins) == k - 1
    assert QuantizedDiversity(0).bin(bins) == 0
    assert QuantizedDiversity(SCALE).bin(bins) == bins - 1
