"""Training evaluator for the small adversarial online knapsack example."""

from __future__ import annotations

from typing import TypedDict

from libreevolve.problems.benchmarks.online_knapsack import Item, Policy, evaluate_streams

CAPACITY = 24
Streams = tuple[tuple[Item, ...], ...]


class Metrics(TypedDict):
    is_valid: bool
    worst_ratio: float
    mean_ratio: float


_LOW_PREFIX = ((3, 3),) * 8

_TRAINING_STREAMS: Streams = (
    _LOW_PREFIX,
    _LOW_PREFIX + ((3, 12),) * 8 + ((3, 48),) * 8,
    ((2, 2), (4, 4)) * 4 + ((6, 54), (2, 32)) * 3,
)


def training_streams() -> Streams:
    """Return the fixed public split, including two indistinguishable prefixes."""
    return _TRAINING_STREAMS


def score_candidate(code: str, streams: Streams) -> Metrics:
    """Replay supplied streams, with a fresh candidate namespace per stream."""
    invalid: Metrics = {"is_valid": False, "worst_ratio": 0.0, "mean_ratio": 0.0}
    class CandidateError(Exception):
        pass

    try:
        compiled = compile(code, "<candidate>", "exec")
    except (SyntaxError, ValueError):
        return invalid
    policy: Policy | None = None

    def decide(weight: int, value: int, remaining: int, capacity: int, step: int) -> bool:
        nonlocal policy
        try:
            if step == 0:
                namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
                exec(compiled, namespace)  # noqa: S102
                entrypoint = namespace.get("decide_accept")
                if not callable(entrypoint):
                    raise TypeError("candidate must define decide_accept")
                policy = entrypoint
            assert policy is not None
            return policy(weight, value, remaining, capacity, step)
        except BaseException as error:
            # Includes SystemExit; the search evaluator's subprocess bounds hangs.
            raise CandidateError from error

    try:
        # The simulator requires a plain bool and enforces remaining capacity.
        ratios = evaluate_streams(streams, CAPACITY, decide)
    except (CandidateError, TypeError, ValueError):
        return invalid
    return {"is_valid": True, "worst_ratio": ratios.worst_ratio, "mean_ratio": ratios.mean_ratio}


def evaluate(code: str) -> Metrics:
    """Score search candidates on training streams only."""
    return score_candidate(code, training_streams())
