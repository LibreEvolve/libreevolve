"""Offline, deterministic advice from saved training-generation summaries.

``advise`` accepts ordered records with generation (non-negative integer),
finite best_fitness (higher is better), and occupancy (counts for *all* archive
cells, including zeros). Model weights are [fast, strong] for an explicitly
chosen two-backend weighted route; assigning those labels and applying any
proposal are the caller's responsibility. No runtime or artifact is changed.

Velocity is the window's best-fitness gain per generation, using the first
score as baseline and the maximum score in the window as its endpoint. Entropy
is Shannon entropy of the latest occupancy counts divided by log(cell count).
An empty archive has undefined entropy; a populated one-cell archive has zero.
At least two records are needed to identify a stall. Thresholds and step sizes
are heuristics, not evidence of improved search quality.
"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from fractions import Fraction

from libreevolve.core.config import Config
from libreevolve.llm.role_routing import parse_role_routes


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be finite")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def advise(observations: Sequence[Mapping], settings: Mapping, *, window: int = 5) -> dict:
    """Return JSON-compatible evidence and proposed changes; never mutate inputs.

    Raises ValueError if a result integer exceeds Python's active decimal
    conversion limit.

    The last ``window`` summaries determine velocity; latest occupancy determines
    entropy. No gain in fitness is stalled, and entropy below 0.5 is collapsed,
    except within an absolute tolerance of 1e-12 for floating-point rounding.
    Velocity is a float and can round to zero even when the gain is positive.
    Exploration rises by 0.1 (to 1); inspirations by one (up to 10);
    enabled migration becomes one generation more frequent (minimum 1); and
    the strong-model share rises by 0.1 (up to 0.95). Existing settings above
    heuristic caps are left alone. Collapse also suggests metric_diverse.
    """
    if isinstance(window, bool) or not isinstance(window, int) or window < 2:
        raise ValueError("window must be an integer of at least 2")
    if not isinstance(settings, Mapping) or set(settings) != {
        "explore_ratio", "num_inspirations", "inspiration_strategy",
        "migration_interval", "model_weights",
    }:
        raise ValueError("settings must contain the five advisor fields")
    # Use the real configuration validators, without touching the caller's object.
    Config(explore_ratio=settings["explore_ratio"],
           num_inspirations=settings["num_inspirations"],
           inspiration_strategy=settings["inspiration_strategy"],
           migration_interval=settings["migration_interval"])
    weights = settings["model_weights"]
    routes = parse_role_routes({"mutation": {"backends": [0, 1], "weights": weights}},
                               backend_count=2)
    parsed_weights = routes["mutation"].weights
    if parsed_weights is None:
        raise ValueError("model_weights must contain two positive weights")
    fast, strong = parsed_weights
    scale = max(fast, strong)
    strong_share = (strong / scale) / (fast / scale + strong / scale)

    if not isinstance(observations, (list, tuple)):
        raise ValueError("observations must be a sequence")
    records = []
    for record in observations:
        if not isinstance(record, Mapping) or set(record) != {
            "generation", "best_fitness", "occupancy"
        }:
            raise ValueError("invalid observation fields")
        generation = record["generation"]
        if (isinstance(generation, bool) or not isinstance(generation, int)
                or generation < 0 or (records and generation <= records[-1][0])):
            raise ValueError("generations must be increasing non-negative integers")
        fitness = record["best_fitness"]
        _number(fitness, "best_fitness")
        occupancy = record["occupancy"]
        if not isinstance(occupancy, (list, tuple)):
            raise ValueError("occupancy must be a list of non-negative counts")
        counts = []
        for value in occupancy:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("occupancy must contain non-negative integer counts")
            counts.append(_number(value, "occupancy"))
        records.append((generation, fitness, counts))

    recent = records[-window:]
    velocity = None
    stalled = False
    if len(recent) >= 2:
        best = max(row[1] for row in recent)
        gain = Fraction(best) - Fraction(recent[0][1])
        stalled = gain <= 0
        try:
            velocity = float(gain / (recent[-1][0] - recent[0][0]))
        except OverflowError as exc:
            raise ValueError("fitness velocity must be finite") from exc
        if not math.isfinite(velocity):
            raise ValueError("fitness velocity must be finite")
    entropy = None
    if recent and recent[-1][2] and max(recent[-1][2]) > 0:
        counts = recent[-1][2]
        maximum = max(counts)
        scaled = [n / maximum for n in counts]
        total = math.fsum(scaled)
        entropy = (0.0 if len(counts) == 1 else
                   -math.fsum((n / total) * math.log(n / total) for n in scaled if n > 0)
                   / math.log(len(counts)))
        entropy = min(1.0, max(0.0, entropy))
    collapsed = (entropy is not None and entropy < 0.5
                 and not math.isclose(entropy, 0.5, rel_tol=0.0, abs_tol=1e-12))
    evidence = {"window": window, "observations": len(recent),
                "first_generation": recent[0][0] if recent else None,
                "last_generation": recent[-1][0] if recent else None,
                "velocity": velocity, "entropy": entropy,
                "baseline_fitness": recent[0][1] if recent else None,
                "window_best_fitness": max(row[1] for row in recent) if recent else None,
                "archive_cells": len(recent[-1][2]) if recent else 0,
                "occupied_cells": sum(n > 0 for n in recent[-1][2]) if recent else 0,
                "stalled": stalled, "collapsed": collapsed}
    changes = []

    def propose(field: str, new: object, reason: str) -> None:
        old = settings[field]
        if old != new:
            changes.append({"field": field, "old": list(old) if field == "model_weights" else old,
                            "new": new, "reason": reason})

    if stalled or collapsed:
        reason = "stalled fitness and collapsed occupancy" if stalled and collapsed else (
            "stalled fitness" if stalled else "collapsed occupancy")
        propose("explore_ratio", min(1.0, settings["explore_ratio"] + 0.1), reason)
        if settings["num_inspirations"] < 10:
            propose("num_inspirations", settings["num_inspirations"] + 1, reason)
        if settings["migration_interval"] > 1:
            propose("migration_interval", settings["migration_interval"] - 1, reason)
        if strong_share < 0.95:
            new_strong = min(0.95, strong_share + 0.1)
            propose("model_weights", [1.0 - new_strong, new_strong], reason)
        if collapsed:
            propose("inspiration_strategy", "metric_diverse", reason)

    # Revalidate the proposed values through the same supported contracts.
    proposed = dict(settings)
    proposed.update({change["field"]: change["new"] for change in changes})
    Config(explore_ratio=proposed["explore_ratio"], num_inspirations=proposed["num_inspirations"],
           inspiration_strategy=proposed["inspiration_strategy"],
           migration_interval=proposed["migration_interval"])
    parse_role_routes({"mutation": {"backends": [0, 1], "weights": proposed["model_weights"]}},
                      backend_count=2)
    result = {"schema": "libreevolve.evox_advice.v1", "evidence": evidence, "changes": changes}
    json.dumps(result, allow_nan=False)
    return result


def _replay_advice(observations: Sequence[Mapping], settings: Mapping,
                   *, window: int = 5) -> list[dict]:
    """Replay offline proposals at each generation boundary.

    Settings advance only in a private simulation so later advice reflects
    earlier proposals. Each returned event snapshots the evidence and values
    for one changed field; the supplied summaries and settings stay untouched.
    """
    # Validate the complete history up front, including ordering between the
    # rolling windows. ``advise`` also validates settings and window bounds.
    advise(observations, settings, window=window)

    simulated = dict(settings)
    if isinstance(simulated.get("model_weights"), (list, tuple)):
        simulated["model_weights"] = list(simulated["model_weights"])
    rolling: list[Mapping] = []
    events: list[dict] = []
    for record in observations:
        rolling.append(record)
        if len(rolling) > window:
            del rolling[0]
        result = advise(rolling, simulated, window=window)
        generation = record["generation"]
        for change in result["changes"]:
            event = {
                "type": "proposed_policy_change",
                "generation": generation,
                "field": change["field"],
                "old": change["old"],
                "new": change["new"],
                "reason": change["reason"],
                "evidence": result["evidence"].copy(),
            }
            events.append(event)
            simulated[change["field"]] = change["new"]

    json.dumps(events, allow_nan=False)
    return events
