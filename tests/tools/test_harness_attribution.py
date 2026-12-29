"""Offline attribution over declared, matched observations."""
import json
from copy import deepcopy

import pytest

from libreevolve.tools.harness_attribution import build_report


@pytest.fixture
def matrix():
    return {
        "anchor_evolvers": ["e1", "e2"],
        "anchor_task_agents": ["a", "b", "c"],
        "baselines": {
            "a": {"id": "base-a", "score": 0.1},
            "b": {"id": "base-b", "score": 0.5},
            "c": {"id": "base-c", "score": 0.95},
        },
        "cells": [
            {"evolver": "e1", "task_agent": "a", "baseline_id": "base-a", "score": 0.3, "prompt_loaded": True, "trace_adherence": None},
            {"evolver": "e1", "task_agent": "b", "baseline_id": "base-b", "score": 0.6, "prompt_loaded": False, "trace_adherence": True},
            {"evolver": "e1", "task_agent": "c", "baseline_id": "base-c", "score": 0.95},
            {"evolver": "e2", "task_agent": "a", "baseline_id": "base-a", "score": 0.0, "prompt_loaded": None, "trace_adherence": False},
            {"evolver": "e2", "task_agent": "b", "baseline_id": "base-b", "score": 0.8, "prompt_loaded": True},
            {"evolver": "e2", "task_agent": "c", "baseline_id": "base-c", "score": 1.0},
        ],
        "score_ceiling": 1.0,
        "ceiling_tolerance": 0.1,
    }


def test_asymmetric_matrix_and_independent_denominators(matrix):
    report = build_report(matrix)
    assert report["schema"] == "libreevolve.harness_attribution_matrix.v1"
    assert report["delta_grid"]["e1"] == pytest.approx({"a": .2, "b": .1, "c": 0})
    assert report["delta_grid"]["e2"] == pytest.approx({"a": -.1, "b": .3, "c": .05})
    assert report["harness_updating_mean"] == pytest.approx({"e1": .1, "e2": 1 / 12})
    assert report["harness_benefit_max"] == pytest.approx({"a": .2, "b": .3, "c": .05})
    assert report["prompt_loaded_rate"] == {"positive": 2, "eligible": 3, "rate": 2 / 3}
    assert report["trace_adherence_rate"] == {"positive": 1, "eligible": 2, "rate": 1 / 2}
    assert report["metadata"]["evidence"] == "in-situ, not held-out"
    assert report["metadata"]["ceiling_compression_candidates"] == ["c"]
    assert build_report({**matrix, "cells": list(reversed(matrix["cells"]))}) == report


def test_signed_delta_contract_when_all_evolvers_lose(matrix):
    doc = " ".join(build_report.__doc__.split())
    assert "cell score minus the matched task-agent baseline score" in doc

    matrix["baselines"]["a"]["score"] = 0.5
    report = build_report(matrix)
    assert report["harness_benefit_max"]["a"] == pytest.approx(-0.2)


def test_unavailable_rates_and_ceiling(matrix):
    for cell in matrix["cells"]:
        cell.pop("prompt_loaded", None)
        cell.pop("trace_adherence", None)
    del matrix["score_ceiling"]
    del matrix["ceiling_tolerance"]
    report = build_report(matrix)
    assert report["prompt_loaded_rate"] == {"positive": 0, "eligible": 0, "rate": None}
    assert report["trace_adherence_rate"] == {"positive": 0, "eligible": 0, "rate": None}
    assert report["metadata"]["ceiling_compression_candidates"] is None


@pytest.mark.parametrize("mutation", [
    lambda m: m["cells"].pop(),
    lambda m: m["cells"].append(deepcopy(m["cells"][0])),
    lambda m: m["cells"][0].update(baseline_id="wrong"),
    lambda m: m["cells"][0].update(score=float("nan")),
    lambda m: m["baselines"]["a"].update(score=float("inf")),
    lambda m: m["cells"][0].update(prompt_loaded=1),
    lambda m: m["anchor_evolvers"].append("e1"),
    lambda m: m["anchor_task_agents"].clear(),
    lambda m: m["cells"][0].update(evolver="unknown"),
    lambda m: m["baselines"].pop("a"),
    lambda m: m.update(ceiling_tolerance=-1),
    lambda m: m["cells"][0].update(score=1.1),
])
def test_invalid_matrix_rejected(matrix, mutation):
    mutation(matrix)
    with pytest.raises(ValueError):
        build_report(matrix)


def test_nonfinite_delta_rejected(matrix):
    del matrix["score_ceiling"]
    del matrix["ceiling_tolerance"]
    matrix["baselines"]["a"]["score"] = -1e308
    matrix["cells"][0]["score"] = 1e308
    with pytest.raises(ValueError):
        build_report(matrix)


def test_updating_mean_preserves_cancellation(matrix):
    del matrix["score_ceiling"]
    del matrix["ceiling_tolerance"]
    matrix["baselines"]["a"]["score"] = 0
    matrix["baselines"]["b"]["score"] = 2**53 - 1
    matrix["baselines"]["c"]["score"] = 0
    for cell in matrix["cells"]:
        cell["score"] = {"a": 2**53, "b": 0, "c": 0}[cell["task_agent"]]
    report = build_report(matrix)
    assert report["harness_updating_mean"] == {"e1": 1 / 3, "e2": 1 / 3}

    matrix["anchor_evolvers"] = ["e1"]
    matrix["anchor_task_agents"] = ["a", "b"]
    del matrix["baselines"]["c"]
    matrix["baselines"]["a"]["score"] = -1
    matrix["baselines"]["b"]["score"] = 2**53
    matrix["cells"] = [cell for cell in matrix["cells"]
                       if cell["evolver"] == "e1" and cell["task_agent"] != "c"]
    assert build_report(matrix)["harness_updating_mean"] == {"e1": 0.5}


def test_ceiling_cutoff_is_inclusive_in_decimal(matrix):
    matrix["ceiling_tolerance"] = 0.05
    matrix["baselines"]["b"]["score"] = 0.9499999999999998
    assert build_report(matrix)["metadata"]["ceiling_compression_candidates"] == ["c"]


@pytest.mark.parametrize("field", ["baseline", "cell", "ceiling", "tolerance"])
def test_integers_outside_exact_range_are_rejected(matrix, field):
    matrix["baselines"]["a"]["score"] = 2**53
    matrix["cells"][0]["score"] = 2**53
    matrix["score_ceiling"] = 2**53
    if field == "baseline":
        matrix["baselines"]["a"]["score"] = 2**53 + 1
    elif field == "cell":
        matrix["cells"][0]["score"] = 2**53 + 1
    elif field == "ceiling":
        matrix["score_ceiling"] = 2**53 + 1
    else:
        matrix["ceiling_tolerance"] = 2**53 + 1
    with pytest.raises(ValueError, match="exact score range"):
        build_report(matrix)


def test_public_contract_exposes_input_and_nullable_output_types():
    from typing import get_type_hints
    from libreevolve.tools.harness_attribution import (
        AttributionReport, Cell, MatrixInput, ObservationRate, ReportMetadata,
    )

    hints = get_type_hints(build_report)
    assert hints == {"data": MatrixInput, "return": AttributionReport}
    assert get_type_hints(Cell)["prompt_loaded"] == bool | None
    assert get_type_hints(ObservationRate)["rate"] == float | None
    assert get_type_hints(ReportMetadata)["ceiling_compression_candidates"] == list[str] | None


@pytest.mark.parametrize("axis", ["anchor_evolvers", "anchor_task_agents"])
def test_json_colliding_anchor_spellings_are_rejected(matrix, axis):
    valid_spelling, surrogate_spelling = "🧪", "\ud83e\uddea"
    if axis == "anchor_evolvers":
        matrix[axis] = [valid_spelling, surrogate_spelling]
        source_cells = matrix["cells"]
        matrix["cells"] = [
            {**cell, "evolver": evolver}
            for evolver in matrix[axis]
            for cell in source_cells if cell["evolver"] == "e1"
        ]
    else:
        matrix[axis] = [valid_spelling, surrogate_spelling]
        matrix["baselines"] = {
            valid_spelling: {"id": "base-valid", "score": 0.1},
            surrogate_spelling: {"id": "base-surrogate", "score": 0.1},
        }
        matrix["cells"] = [
            {"evolver": evolver, "task_agent": agent, "baseline_id": baseline_id, "score": score}
            for evolver in matrix["anchor_evolvers"]
            for agent, baseline_id, score in [
                (valid_spelling, "base-valid", 0.2),
                (surrogate_spelling, "base-surrogate", 0.3),
            ]
        ]
    with pytest.raises(ValueError, match="surrogate"):
        build_report(matrix)


@pytest.mark.parametrize("identity", ["\ud800", "\ud83e\uddea"])
@pytest.mark.parametrize("location", ["baseline_key", "baseline_id", "cell_evolver", "cell_agent", "cell_baseline_id"])
def test_surrogate_code_points_are_rejected_at_identity_boundaries(matrix, identity, location):
    if location == "baseline_key":
        matrix["baselines"][identity] = matrix["baselines"].pop("a")
    elif location == "baseline_id":
        matrix["baselines"]["a"]["id"] = identity
        matrix["cells"][0]["baseline_id"] = identity
    elif location == "cell_evolver":
        matrix["cells"][0]["evolver"] = identity
    elif location == "cell_agent":
        matrix["cells"][0]["task_agent"] = identity
    else:
        matrix["cells"][0]["baseline_id"] = identity
    with pytest.raises(ValueError, match="surrogate"):
        build_report(matrix)


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_valid_multilingual_anchors_survive_json_round_trip(matrix, ensure_ascii):
    matrix["anchor_evolvers"] = ["evoluteur-雪", "🧪-разработчик"]
    matrix["anchor_task_agents"] = ["агент-é", "猫-agent", "agente-🧭"]
    matrix["baselines"] = {
        agent: {"id": f"base-{agent}", "score": score}
        for agent, score in zip(matrix["anchor_task_agents"], [0.1, 0.5, 0.95])
    }
    matrix["cells"] = [
        {
            **cell,
            "evolver": evolver,
            "task_agent": agent,
            "baseline_id": matrix["baselines"][agent]["id"],
            "score": score,
        }
        for cell, (evolver, agent, score) in zip(
            matrix["cells"],
            [
                (matrix["anchor_evolvers"][0], matrix["anchor_task_agents"][0], 0.3),
                (matrix["anchor_evolvers"][0], matrix["anchor_task_agents"][1], 0.6),
                (matrix["anchor_evolvers"][0], matrix["anchor_task_agents"][2], 0.95),
                (matrix["anchor_evolvers"][1], matrix["anchor_task_agents"][0], 0.0),
                (matrix["anchor_evolvers"][1], matrix["anchor_task_agents"][1], 0.8),
                (matrix["anchor_evolvers"][1], matrix["anchor_task_agents"][2], 1.0),
            ],
        )
    ]
    expected = build_report(matrix)
    round_tripped = json.loads(json.dumps(expected, ensure_ascii=ensure_ascii))
    assert round_tripped == expected
    assert round_tripped["delta_grid"] == expected["delta_grid"]
    assert round_tripped["delta_grid"][matrix["anchor_evolvers"][0]] == pytest.approx(
        dict(zip(matrix["anchor_task_agents"], [0.2, 0.1, 0.0]))
    )
    assert round_tripped["delta_grid"][matrix["anchor_evolvers"][1]] == pytest.approx(
        dict(zip(matrix["anchor_task_agents"], [-0.1, 0.3, 0.05]))
    )
    assert round_tripped["harness_updating_mean"] == pytest.approx(
        {matrix["anchor_evolvers"][0]: 0.1, matrix["anchor_evolvers"][1]: 1 / 12}
    )
    assert round_tripped["harness_benefit_max"] == pytest.approx(
        dict(zip(matrix["anchor_task_agents"], [0.2, 0.3, 0.05]))
    )
    assert round_tripped["metadata"]["ceiling_compression_candidates"] == [matrix["anchor_task_agents"][2]]
