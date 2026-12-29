"""Score trusted local dispatch rules on deterministic synthetic job shops."""

from pathlib import Path
from typing import TypedDict

if __package__:
    from . import job_shop_simulator as simulator
else:  # The evaluator loads validate.py directly from a scaffolded directory.
    import job_shop_simulator as simulator


class Metrics(TypedDict):
    is_valid: bool
    mean_spt_ratio: float
    mean_fifo_ratio: float


def _instances(seeds: tuple[int, ...]) -> tuple[simulator.Instance, ...]:
    return tuple(
        simulator.generate_instance(size, size, seed=seed)
        for size in (6, 10)
        for seed in seeds
    )


def training_cases() -> tuple[simulator.Instance, ...]:
    return _instances((123, 321, 456, 654))


def holdout_cases() -> tuple[simulator.Instance, ...]:
    path = Path(__file__).parent / "held_out" / "seeds.txt"
    return _instances(tuple(map(int, path.read_text(encoding="utf-8").split())))


def _score(code: str, cases: tuple[simulator.Instance, ...]) -> Metrics:
    invalid: Metrics = {"is_valid": False, "mean_spt_ratio": 0.0, "mean_fifo_ratio": 0.0}
    namespace: dict[str, object] = {"__name__": "_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        priority = namespace.get("priority")
        if not callable(priority):
            return invalid
        result = simulator.evaluate(cases, priority)
    except (Exception, SystemExit):
        # A bad priority anywhere invalidates the whole corpus, not just one case.
        return invalid
    return {
        "is_valid": True,
        "mean_spt_ratio": result.mean_spt_ratio,
        "mean_fifo_ratio": result.mean_fifo_ratio,
    }


def evaluate(code: str) -> Metrics:
    """Search fitness uses only the training cases."""
    return _score(code, training_cases())


def evaluate_holdout(code: str) -> Metrics:
    """Report a frozen candidate on the bundled, non-scaffolded split only."""
    return _score(code, holdout_cases())
