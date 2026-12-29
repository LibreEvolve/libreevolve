"""Summarize declared in-situ scores; this module performs no evaluations.

``build_report`` accepts ordered nonempty anchor lists, a mapping from task
agent to baseline ``{"id": str, "score": number}``, and one cell per pair.
Each cell declares evolver, task_agent, baseline_id, and score. Optional
prompt_loaded and trace_adherence values are independent booleans or None;
missing values are unobserved, not failures. The report is JSON-serializable.

An optional score_ceiling and nonnegative ceiling_tolerance (both required
together) flag baselines within that absolute distance of the ceiling. Such
flags indicate possible compression, not proof of a ceiling effect. The inclusive
cutoff is ceiling minus tolerance, computed exactly from the decimal string
representations of the inputs. Integers outside [-2**53, 2**53] are rejected
to avoid losing precision when converted to floating point. Inputs
must describe in-situ observations; the caller is responsible for their
provenance and for ensuring the declared baselines are genuinely matched.
"""

import math
from collections.abc import Mapping
from fractions import Fraction
from typing import Literal, NotRequired, TypedDict


SCHEMA = "libreevolve.harness_attribution_matrix.v1"


Number = int | float


class Baseline(TypedDict):
    id: str
    score: Number


class Cell(TypedDict):
    evolver: str
    task_agent: str
    baseline_id: str
    score: Number
    prompt_loaded: NotRequired[bool | None]
    trace_adherence: NotRequired[bool | None]


class MatrixInput(TypedDict):
    anchor_evolvers: list[str]
    anchor_task_agents: list[str]
    baselines: dict[str, Baseline]
    cells: list[Cell]
    score_ceiling: NotRequired[Number]
    ceiling_tolerance: NotRequired[Number]


class ObservationRate(TypedDict):
    positive: int
    eligible: int
    rate: float | None


class ReportMetadata(TypedDict):
    evidence: str
    score_ceiling: float | None
    ceiling_tolerance: float | None
    ceiling_compression_candidates: list[str] | None


class AttributionReport(TypedDict):
    schema: str
    anchor_evolvers: list[str]
    anchor_task_agents: list[str]
    delta_grid: dict[str, dict[str, float]]
    harness_updating_mean: dict[str, float]
    harness_benefit_max: dict[str, float]
    prompt_loaded_rate: ObservationRate
    trace_adherence_rate: ObservationRate
    metadata: ReportMetadata


def _name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("identities must be nonempty strings")
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ValueError("identities must not contain surrogate code points")
    return value


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("scores and ceiling parameters must be finite numbers")
    if isinstance(value, int) and abs(value) > 2**53:
        raise ValueError("integer outside the exact score range")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("number out of range") from exc
    if not math.isfinite(result):
        raise ValueError("scores and ceiling parameters must be finite numbers")
    return result


def _anchors(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError("anchors must be nonempty lists")
    names = [_name(item) for item in value]
    if len(set(names)) != len(names):
        raise ValueError("duplicate anchor")
    return names


def _rate(cells: list[Cell], key: Literal["prompt_loaded", "trace_adherence"]) -> ObservationRate:
    observations = [cell.get(key) for cell in cells]
    if any(value is not None and type(value) is not bool for value in observations):
        raise ValueError(f"{key} must be a boolean or unavailable")
    eligible = sum(value is not None for value in observations)
    positive = sum(value is True for value in observations)
    return {"positive": positive, "eligible": eligible,
            "rate": positive / eligible if eligible else None}


def build_report(data: MatrixInput) -> AttributionReport:
    """Validate a complete rectangular matrix and return its attribution report.

    Each signed delta is the cell score minus the matched task-agent baseline
    score. Updating is the row mean of these deltas and benefit is the column
    maximum. Both summarize only the supplied anchors.
    Rates use each field's observed cells as its own denominator.
    """
    if not isinstance(data, Mapping):
        raise ValueError("matrix must be a mapping")
    try:
        evolvers = _anchors(data["anchor_evolvers"])
        agents = _anchors(data["anchor_task_agents"])
        baselines = data["baselines"]
        cells = data["cells"]
    except KeyError as exc:
        raise ValueError("missing matrix field") from exc
    if not isinstance(baselines, Mapping):
        raise ValueError("baselines must match the task agents")
    for baseline_key in baselines:
        _name(baseline_key)
    if set(baselines) != set(agents):
        raise ValueError("baselines must match the task agents")
    baseline_values = {}
    for agent in agents:
        baseline = baselines[agent]
        if not isinstance(baseline, Mapping) or "id" not in baseline or "score" not in baseline:
            raise ValueError("baseline needs an id and score")
        baseline_values[agent] = (_name(baseline["id"]), _number(baseline["score"]))

    if ("score_ceiling" in data) != ("ceiling_tolerance" in data):
        raise ValueError("ceiling and tolerance must be specified together")
    ceiling = tolerance = None
    if "score_ceiling" in data:
        ceiling = _number(data["score_ceiling"])
        tolerance = _number(data["ceiling_tolerance"])
        if tolerance < 0 or any(score > ceiling for _, score in baseline_values.values()):
            raise ValueError("invalid ceiling or baseline above ceiling")

    if not isinstance(cells, list):
        raise ValueError("cells must be a list")
    grid = {evolver: {} for evolver in evolvers}
    for cell in cells:
        if not isinstance(cell, Mapping):
            raise ValueError("cell must be a mapping")
        try:
            evolver, agent = _name(cell["evolver"]), _name(cell["task_agent"])
            baseline_id, score = _name(cell["baseline_id"]), _number(cell["score"])
        except KeyError as exc:
            raise ValueError("missing cell field") from exc
        if evolver not in grid or agent not in baseline_values:
            raise ValueError("cell has unknown anchor")
        if agent in grid[evolver]:
            raise ValueError("duplicate cell")
        if baseline_id != baseline_values[agent][0]:
            raise ValueError("baseline identity mismatch")
        if ceiling is not None and score > ceiling:
            raise ValueError("score above ceiling")
        delta = score - baseline_values[agent][1]
        if not math.isfinite(delta):
            raise ValueError("nonfinite delta")
        grid[evolver][agent] = Fraction(score) - Fraction(baseline_values[agent][1])
    if any(len(row) != len(agents) for row in grid.values()):
        raise ValueError("incomplete matrix")
    grid = {e: {a: grid[e][a] for a in agents} for e in evolvers}
    updating = {e: float(sum(grid[e].values()) / len(agents)) for e in evolvers}
    benefit = {a: float(max(grid[e][a] for e in evolvers)) for a in agents}
    float_grid = {e: {a: float(grid[e][a]) for a in agents} for e in evolvers}
    candidates = None if ceiling is None else [
        a for a in agents
        if Fraction(str(baseline_values[a][1])) >= Fraction(str(ceiling)) - Fraction(str(tolerance))
    ]
    return {
        "schema": SCHEMA,
        "anchor_evolvers": evolvers.copy(),
        "anchor_task_agents": agents.copy(),
        "delta_grid": float_grid,
        "harness_updating_mean": updating,
        "harness_benefit_max": benefit,
        "prompt_loaded_rate": _rate(cells, "prompt_loaded"),
        "trace_adherence_rate": _rate(cells, "trace_adherence"),
        "metadata": {
            "evidence": "in-situ, not held-out",
            "score_ceiling": ceiling,
            "ceiling_tolerance": tolerance,
            "ceiling_compression_candidates": candidates,
        },
    }
