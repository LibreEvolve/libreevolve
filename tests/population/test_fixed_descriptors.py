"""Offline tests for calibrated, fixed MAP-Elites descriptor axes.

Evaluator-emitted descriptor coordinates are split and validated by the real
evaluator helper, then binned by ``MAPElites`` under declared bounds. No
subprocesses or model requests are involved.
"""

from __future__ import annotations

import json
import random

import pytest

from libreevolve.core.evaluator import _split_evaluator_descriptors
from libreevolve.population.cvt_elites import DescriptorSpace
from libreevolve.population.map_elites import (
    FIXED_DESCRIPTOR_BIN_RULE,
    MAP_ELITES_FIXED_DESCRIPTOR_MODEL_SCHEMA,
    MISSING_FIXED_DESCRIPTOR_REASON,
    MAPElites,
    fixed_descriptor_bin,
)
from libreevolve.population.program import Program

SPACE = DescriptorSpace.from_config(
    {"speed": [0.0, 10.0], "memory": [-1.0, 1.0], "depth": [0, 4]}
)
AXES = ["descriptor:speed", "descriptor:memory", "descriptor:depth"]


def _evaluated(pid: str, fitness: float, raw_result: dict) -> Program:
    """Build a program from an evaluator result the way the evaluator does."""
    metrics, descriptors = _split_evaluator_descriptors(raw_result, SPACE)
    metadata = {"descriptors": descriptors} if descriptors is not None else {}
    return Program(
        id=pid,
        code=f"x = {pid!r}\n",
        fitness=fitness,
        metrics={k: float(v) for k, v in metrics.items()},
        evaluation={"is_valid": True, "metadata": metadata},
    )


def _fixed_archive(**kwargs) -> MAPElites:
    kwargs.setdefault("bins", 4)
    return MAPElites(
        descriptor_axes=AXES,
        descriptor_bounds=SPACE,
        fixed_descriptor_model=True,
        rng=random.Random(0),
        **kwargs,
    )


# --- calibrated bins ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0),
        (2.4999, 0),
        (2.5, 1),
        (5.0, 2),
        (7.5, 3),
        (10.0, 3),
        (-3.0, 0),
        (99.0, 3),
    ],
)
def test_fixed_bin_edges_are_lo_plus_k_span_over_bins(value, expected):
    assert fixed_descriptor_bin(value, (0.0, 10.0), 4) == expected


def test_fixed_bin_uses_exact_rational_edges_not_float_products():
    # 0.29 * 100 == 28.999999999999996 in floats, but the float nearest 0.29
    # is below 0.29, so the exact bin is 28; 0.3 * 10 rounds to 3.0 and the
    # nearest float to 0.3 is also below 0.3, so the exact bin is 2.
    assert fixed_descriptor_bin(0.29, (0.0, 1.0), 100) == 28
    assert fixed_descriptor_bin(0.3, (0.0, 1.0), 10) == 2
    assert fixed_descriptor_bin(0.5, (0.0, 1.0), 10) == 5
    assert fixed_descriptor_bin(-0.5, (-1.0, 1.0), 4) == 1


@pytest.mark.parametrize(
    "bad",
    [(1.0, 1.0), (2.0, 1.0), (0.0, float("inf")), [0.0], "01", (True, 2.0)],
)
def test_fixed_bin_rejects_invalid_bounds(bad):
    with pytest.raises(ValueError):
        fixed_descriptor_bin(0.5, bad, 4)


def test_fixed_bin_rejects_nonfinite_values_and_bad_bins():
    with pytest.raises(ValueError):
        fixed_descriptor_bin(float("nan"), (0.0, 1.0), 4)
    with pytest.raises(ValueError):
        fixed_descriptor_bin(0.5, (0.0, 1.0), 0)


# --- evaluator descriptors map to fixed cells ---------------------------------


def test_evaluator_descriptors_map_to_declared_cells():
    archive = _fixed_archive()
    program = _evaluated(
        "p1", 0.5, {"score": 0.5, "descriptors": {"speed": 5.0, "memory": -1.0, "depth": 4}}
    )
    event = archive.add(program)
    assert event["admitted"] is True
    assert event["cell"] == [2, 0, 3]
    assert event["descriptors"] == {
        "descriptor:speed": 0.5,
        "descriptor:memory": 0.0,
        "descriptor:depth": 1.0,
    }
    assert archive.cell_for_descriptor_values(
        {"descriptor:speed": 5.0, "descriptor:memory": -1.0, "descriptor:depth": 4}
    ) == (2, 0, 3)


def test_positional_evaluator_descriptors_use_declared_axis_order():
    archive = _fixed_archive()
    event = archive.add(_evaluated("p1", 0.1, {"score": 0.1, "descriptors": [9.9, 0.0, 1]}))
    assert event["cell"] == [3, 2, 1]


def test_cells_do_not_drift_as_archive_grows_or_insertion_order_changes():
    rng = random.Random(7)
    records = [
        (
            f"p{i}",
            rng.random(),
            {
                "speed": rng.uniform(0.0, 10.0),
                "memory": rng.uniform(-1.0, 1.0),
                "depth": rng.uniform(0.0, 4.0),
            },
        )
        for i in range(60)
    ]
    probe = {"speed": 3.3, "memory": 0.2, "depth": 2.0}
    first = _fixed_archive()
    first_probe = first.add(_evaluated("probe", 0.0, {"descriptors": probe}))["cell"]
    for pid, fitness, desc in records:
        first.add(_evaluated(pid, fitness, {"descriptors": desc}))
    late = _fixed_archive()
    for pid, fitness, desc in reversed(records):
        late.add(_evaluated(pid, fitness, {"descriptors": desc}))
    late_probe = late.add(_evaluated("probe", 0.0, {"descriptors": probe}))["cell"]
    assert first_probe == late_probe == [1, 2, 2]
    first_cells = {c["program_id"]: c["cell"] for c in first.state_snapshot()["cells"]}
    for pid, _fitness, desc in records:
        expected = list(
            late.cell_for_descriptor_values({f"descriptor:{k}": v for k, v in desc.items()})
        )
        if pid in first_cells:
            assert first_cells[pid] == expected
    # Both archives keep the same elites per cell regardless of insertion order.
    occupants = lambda a: {  # noqa: E731
        tuple(c["cell"]): c["program_id"] for c in a.state_snapshot()["cells"]
    }
    assert {k: v for k, v in occupants(first).items() if v != "probe"} == {
        k: v for k, v in occupants(late).items() if v != "probe"
    }


def test_calibrated_metric_and_metadata_axes_use_raw_values():
    archive = MAPElites(
        bins=5,
        descriptor_axes=[
            "metric:latency_ms",
            "evaluation_metadata:stats.depth",
            "performance",
        ],
        descriptor_bounds={
            "metric:latency_ms": (0.0, 500.0),
            "evaluation_metadata:stats.depth": [10, 20],
        },
        fixed_descriptor_model=True,
    )
    program = Program(
        id="m1",
        code="x = 1\n",
        fitness=0.9,
        metrics={"latency_ms": 250.0},
        metadata={"normalized_metrics": {"latency_ms": 0.0}},
        evaluation={"is_valid": True, "metadata": {"stats": {"depth": 19}}},
    )
    event = archive.add(program)
    # Calibrated metric axes bin the raw metric, not normalized_metrics.
    assert event["cell"] == [2, 4, 4]


def test_partial_calibration_keeps_uncalibrated_axes_unchanged():
    plain = MAPElites(bins=4, descriptor_axes=["descriptor:speed", "performance", "complexity"])
    calibrated = MAPElites(
        bins=4,
        descriptor_axes=["descriptor:speed", "performance", "complexity"],
        descriptor_bounds={"descriptor:speed": (0.0, 10.0)},
    )
    program = _evaluated("p1", 0.6, {"descriptors": {"speed": 8.0, "memory": 0.0, "depth": 0}})
    plain_cell, _ = plain._cell_with_descriptors(program)
    calibrated_cell, _ = calibrated._cell_with_descriptors(program)
    assert plain_cell[0] == 3  # 8.0 clamps to 1.0 on the unit interval
    assert calibrated_cell[0] == 3  # 8.0 / 10 -> bin 3 of 4
    assert plain_cell[1:] == calibrated_cell[1:]
    low = _evaluated("p2", 0.6, {"descriptors": {"speed": 0.8, "memory": 0.0, "depth": 0}})
    assert plain._cell(low)[0] == 3
    assert calibrated._cell(low)[0] == 0


# --- strict fixed model ----------------------------------------------------------


def test_fixed_model_rejects_missing_descriptor_instead_of_edge_binning():
    archive = _fixed_archive()
    event = archive.add(_evaluated("p1", 0.5, {"score": 0.5}))
    assert event["reason"] == MISSING_FIXED_DESCRIPTOR_REASON
    assert event["missing_descriptor_axes"] == AXES
    assert event["admitted"] is False
    assert event["cell"] is None
    assert archive.occupied_cells() == []
    lenient = MAPElites(bins=4, descriptor_axes=AXES, descriptor_bounds=SPACE)
    assert lenient.add(_evaluated("p1", 0.5, {"score": 0.5}))["cell"] == [0, 0, 0]


def test_fixed_model_refuses_diversity_and_uncalibrated_axes():
    with pytest.raises(ValueError, match="diversity"):
        MAPElites(fixed_descriptor_model=True)
    with pytest.raises(ValueError, match="requires descriptor_bounds"):
        MAPElites(
            descriptor_axes=["descriptor:speed", "performance", "complexity"],
            fixed_descriptor_model=True,
        )
    archive = MAPElites(
        descriptor_axes=["performance", "complexity", "candidate_metadata:x"],
        descriptor_bounds={"candidate_metadata:x": (0, 1)},
        fixed_descriptor_model=True,
    )
    assert archive.insertion_order_independent is True
    assert MAPElites().insertion_order_independent is False


@pytest.mark.parametrize(
    ("bounds", "match"),
    [
        ({"descriptor:other": (0, 1)}, "outside descriptor_axes"),
        ({"performance": (0, 1)}, "builtin axis"),
        ({"descriptor:speed": (1, 1)}, "lo < hi"),
        ({"descriptor:speed": (0, float("nan"))}, "finite"),
        ({"descriptor:speed": "0,1"}, r"\[lo, hi\]"),
        ([("descriptor:speed", (0, 1))], "mapping"),
    ],
)
def test_descriptor_bounds_validation(bounds, match):
    with pytest.raises(ValueError, match=match):
        MAPElites(
            descriptor_axes=["descriptor:speed", "performance", "complexity"],
            descriptor_bounds=bounds,
        )


def test_descriptor_space_must_declare_every_descriptor_axis():
    with pytest.raises(ValueError, match="not declared by the descriptor space"):
        MAPElites(
            descriptor_axes=["descriptor:speed", "descriptor:width", "performance"],
            descriptor_bounds=SPACE,
        )
    archive = MAPElites(
        descriptor_axes=["descriptor:speed", "performance", "complexity"],
        descriptor_bounds=SPACE,
    )
    assert archive.descriptor_bounds == {"descriptor:speed": (0.0, 10.0)}


def test_fixed_model_flag_must_be_boolean():
    with pytest.raises(ValueError, match="boolean"):
        MAPElites(descriptor_axes=AXES, descriptor_bounds=SPACE, fixed_descriptor_model=1)


def test_cell_for_descriptor_values_validation():
    archive = _fixed_archive()
    with pytest.raises(ValueError, match="missing axis"):
        archive.cell_for_descriptor_values({"descriptor:speed": 1.0})
    with pytest.raises(ValueError, match="unknown axes"):
        archive.cell_for_descriptor_values(
            {
                "descriptor:speed": 1.0,
                "descriptor:memory": 0.0,
                "descriptor:depth": 0.0,
                "descriptor:extra": 0.0,
            }
        )
    with pytest.raises(ValueError, match="finite"):
        archive.cell_for_descriptor_values(
            {"descriptor:speed": True, "descriptor:memory": 0.0, "descriptor:depth": 0.0}
        )
    with pytest.raises(ValueError, match="uncalibrated"):
        MAPElites().cell_for_descriptor_values({})


# --- snapshots -----------------------------------------------------------------


def _filled_archive() -> tuple[MAPElites, dict[str, Program]]:
    archive = _fixed_archive()
    programs = {}
    for index, desc in enumerate([[1.0, -0.9, 0], [6.0, 0.4, 3], [9.0, 0.9, 2]]):
        program = _evaluated(f"p{index}", 0.1 * index, {"descriptors": desc})
        programs[program.id] = program
        archive.add(program)
    return archive, programs


def test_snapshot_records_fixed_descriptor_model_and_round_trips():
    archive, programs = _filled_archive()
    snapshot = json.loads(json.dumps(archive.state_snapshot()))
    record = snapshot["fixed_descriptor_model"]
    assert record == {
        "schema": MAP_ELITES_FIXED_DESCRIPTOR_MODEL_SCHEMA,
        "strict": True,
        "bins": 4,
        "bin_rule": FIXED_DESCRIPTOR_BIN_RULE,
        "calibrated_axes": [
            {"axis": "descriptor:speed", "bounds": [0.0, 10.0]},
            {"axis": "descriptor:memory", "bounds": [-1.0, 1.0]},
            {"axis": "descriptor:depth", "bounds": [0.0, 4.0]},
        ],
        "insertion_order_independent": True,
    }
    restored = _fixed_archive()
    result = restored.restore_state_snapshot(snapshot, programs)
    assert result["occupied_cell_count"] == 3
    assert restored.state_snapshot() == archive.state_snapshot()
    probe = _evaluated("probe", 0.0, {"descriptors": [4.0, 0.0, 1]})
    assert restored._cell(probe) == archive._cell(probe)


def test_snapshot_restore_rejects_changed_bounds_or_missing_record():
    archive, programs = _filled_archive()
    snapshot = archive.state_snapshot()
    rebounded = MAPElites(
        bins=4,
        descriptor_axes=AXES,
        descriptor_bounds={
            "descriptor:speed": (0.0, 20.0),
            "descriptor:memory": (-1.0, 1.0),
            "descriptor:depth": (0.0, 4.0),
        },
        fixed_descriptor_model=True,
    )
    with pytest.raises(ValueError, match="calibrated_axes must match"):
        rebounded.restore_state_snapshot(snapshot, programs)
    lenient = MAPElites(bins=4, descriptor_axes=AXES, descriptor_bounds=SPACE)
    with pytest.raises(ValueError, match="strict must match"):
        lenient.restore_state_snapshot(snapshot, programs)
    uncalibrated = MAPElites(bins=4, descriptor_axes=AXES)
    with pytest.raises(ValueError, match="unsupported for an archive without"):
        uncalibrated.restore_state_snapshot(snapshot, programs)
    stripped = dict(snapshot)
    del stripped["fixed_descriptor_model"]
    with pytest.raises(ValueError, match="fixed_descriptor_model is required"):
        _fixed_archive().restore_state_snapshot(stripped, programs)
    tampered = json.loads(json.dumps(snapshot))
    tampered["fixed_descriptor_model"]["bin_rule"] = "float_product"
    with pytest.raises(ValueError, match="bin_rule must match"):
        _fixed_archive().restore_state_snapshot(tampered, programs)


def test_default_archive_snapshot_has_no_fixed_descriptor_record():
    archive = MAPElites()
    assert "fixed_descriptor_model" not in archive.state_snapshot()
    assert archive.descriptor_bounds == {}
    assert archive.fixed_descriptor_model is False
