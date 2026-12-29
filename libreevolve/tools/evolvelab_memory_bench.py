"""Offline EvolveLab-style replay, not an estimate of model performance.

Run ``python -m libreevolve.tools.evolvelab_memory_bench`` for JSON. Each
family has two source trajectories from earlier, distinct tasks and two target
instances. The same two scripted proposal choices are available in every arm.
The deterministic policy selects the second choice only when its exact hint is
present in the rendered memory section. Target scores are computed only after
both choices have been made; target outcomes never enter the memory store.
Packing compares first-fit and best-fit bin counts at capacity 10. Routing
compares index-order and nearest-neighbour tours by Manhattan length. The score
is the fraction of instances where the selected proposal has minimum cost
among the two proposals, including ties. Transfer delta is transfer minus cold.

Each target proposal is one *simulated* model call; no model is invoked. Source
calls are replayed historical observations and reported separately, equally
for each arm, including the no-memory control. Prompt token overhead counts
ASCII word runs and individual non-whitespace punctuation in the rendered
memory section (regex ``[A-Za-z0-9_]+|[^\\sA-Za-z0-9_]``). This reproducible
proxy is not a provider tokenizer. No source prompt or completion cost is
estimated. Fresh cold and snapshot-restored transfer stores prevent leakage
between arms. This tiny, hand-designed fixture demonstrates the protocol only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from libreevolve.core.memory_system import MemoryConfig, MemorySystem, RetrievalWeights, Trajectory

_TOKEN = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
_HINTS = {"packing": "packing bestfit", "routing": "routing nearest"}
_QUERIES = {"packing": "packing bins capacity", "routing": "routing tour distance"}
# Public target inputs, with no precomputed results or outcome labels.
_TARGETS = {
    "packing": ((2, 2, 2, 7, 2, 4), (2, 2, 2, 7, 2, 4, 10)),
    "routing": (((0, 0), (8, 0), (1, 0), (9, 0)),
                ((0, 0), (0, 8), (0, 1), (0, 9))),
}


def _sources() -> dict[str, tuple[Trajectory, ...]]:
    return {
        family: (
            Trajectory(f"{family}-source", "success", 0, 0, 1, hypothesis=hint),
            Trajectory(f"{family}-other", "success", 1, 0, 1,
                       hypothesis="unrelated gardening"),
        )
        for family, hint in _HINTS.items()
    }


def _choose(family: str, prompt_section: str) -> int:
    return int(_HINTS[family] in prompt_section)


def _packing_cost(items: Sequence[int], best: bool) -> int:
    bins: list[int] = []
    for item in items:
        fits = [index for index, used in enumerate(bins) if used + item <= 10]
        if not fits:
            bins.append(item)
        else:
            index = max(fits, key=lambda i: bins[i]) if best else fits[0]
            bins[index] += item
    return len(bins)


def _routing_cost(points: Sequence[tuple[int, int]], nearest: bool) -> int:
    def distance(a: int, b: int) -> int:
        return sum(abs(x - y) for x, y in zip(points[a], points[b]))

    unvisited = set(range(1, len(points)))
    current = 0
    cost = 0
    while unvisited:
        nxt = min(unvisited, key=lambda i: (distance(current, i), i)) if nearest else min(unvisited)
        cost += distance(current, nxt)
        unvisited.remove(nxt)
        current = nxt
    return cost + distance(current, 0)


def _score(family: str, choices: Sequence[int]) -> float:
    cost = _packing_cost if family == "packing" else _routing_cost
    successes = 0
    for instance, choice in zip(_TARGETS[family], choices, strict=True):
        costs = (cost(instance, False), cost(instance, True))
        successes += costs[choice] == min(costs)
    return successes / len(choices)


def _evaluate(family: str, system: MemorySystem | None, first_step: int) -> dict[str, object]:
    choices = []
    overhead = 0
    for step, _instance in enumerate(_TARGETS[family]):
        now_step = first_step + step
        if system is not None:
            system.manager.manage(system.store, now_step=now_step)
        section = "" if system is None else system.render_prompt_section(
            _QUERIES[family], now_step=now_step
        )
        overhead += len(_TOKEN.findall(section))
        choices.append(_choose(family, section))
    return {"score": _score(family, choices), "calls": len(choices),
            "prompt_token_overhead": overhead}


def compare(
    configs: Mapping[str, MemoryConfig],
    budgets: Mapping[str, int],
    *,
    sources: Mapping[str, Sequence[Trajectory]] | None = None,
) -> dict[str, object]:
    """Compare named configurations, each against a matched cold target.

    ``budgets`` must name every configuration and ``no_memory`` and equal the
    fixed number of target proposals per family. Optional source trajectories
    replace the default fixture for each family, for controlled experiments.
    Target steps start after the latest source step, or at zero for empty history.
    ``no_memory`` and ``source_calls_per_arm`` are reserved result fields.
    """
    if not configs or {"no_memory", "source_calls_per_arm"} & configs.keys() or not all(
        isinstance(name, str) and name and isinstance(config, MemoryConfig)
        for name, config in configs.items()
    ):
        raise ValueError("configs must have distinct nonempty names and MemoryConfig values")
    if (set(budgets) != set(configs) | {"no_memory"}
            or any(type(value) is not int or value != 2 for value in budgets.values())):
        raise ValueError("budget must be two calls for each arm")
    source_data = _sources() if sources is None else sources
    if set(source_data) != set(_TARGETS):
        raise ValueError("sources must contain both families")
    result: dict[str, object] = {
        "schema": "libreevolve.evolvelab_memory_bench.v1",
        "token_counting": "ASCII word runs and individual non-whitespace punctuation in memory sections",
        "score_definition": "fraction of targets with minimum cost among the two scripted proposals",
        "scope": "synthetic scripted replay; no live model calls",
        "configs": {name: configs[name].to_dict() for name in sorted(configs)},
        "families": {},
    }
    families = result["families"]
    assert isinstance(families, dict)
    for family in sorted(_TARGETS):
        # Materialise once so all arms replay exactly the same source history.
        history = tuple(source_data[family])
        if not all(isinstance(item, Trajectory) for item in history):
            raise ValueError("sources must contain trajectories")
        first_step = max((trajectory.step for trajectory in history), default=-1) + 1
        rows: dict[str, object] = {"source_calls_per_arm": len(history),
                                   "no_memory": _evaluate(family, None, first_step)}
        for name in sorted(configs):
            source = MemorySystem(configs[name])
            for trajectory in history:
                source.observe(trajectory)
            transfer = MemorySystem.from_snapshot(source.to_snapshot())
            cold = MemorySystem(configs[name])
            cold_result = _evaluate(family, cold, first_step)
            transfer_result = _evaluate(family, transfer, first_step)
            rows[name] = {"cold": cold_result, "transfer": transfer_result,
                          "transfer_delta": transfer_result["score"] - cold_result["score"]}
        families[family] = rows
    return result


def to_json(result: Mapping[str, object]) -> str:
    """Return stable, human-readable JSON with a trailing newline."""
    return json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n"


def main() -> None:
    configs = {
        "default": MemoryConfig(),
        "keyword": MemoryConfig(weights=RetrievalWeights(10_000, 0, 0), top_k=1),
        "recency": MemoryConfig(weights=RetrievalWeights(0, 0, 10_000), top_k=1),
    }
    budgets = {name: 2 for name in (*configs, "no_memory")}
    print(to_json(compare(configs, budgets)), end="")


if __name__ == "__main__":
    main()
