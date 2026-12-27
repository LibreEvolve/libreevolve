"""Offline attribution over declared, matched observations."""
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
