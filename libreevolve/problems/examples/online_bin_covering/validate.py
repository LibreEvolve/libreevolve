"""Public streams and exact placement replay for online unit bin covering."""

from __future__ import annotations

from collections.abc import Iterator
from fractions import Fraction
from functools import partial
import json
from pathlib import Path
import random
import subprocess
import sys
from typing import Literal, TypedDict

if __package__:
    from .covering_engine import simulate
    from .covering_engine.policy import Policy, checked_placement
else:  # The evaluator and pinned CLI verifier load this file by path.
    from covering_engine import simulate
    from covering_engine.policy import Policy, checked_placement


class Stream(TypedDict):
    family: Literal["uniform", "weibull"]
    seed: int
    count: int


def training_cases() -> list[Stream]:
    return [
        {"family": "uniform", "seed": 101, "count": 128},
        {"family": "weibull", "seed": 102, "count": 128},
        {"family": "uniform", "seed": 103, "count": 256},
        {"family": "weibull", "seed": 104, "count": 256},
    ]


def items(case: Stream) -> Iterator[Fraction]:
    """Draw only the current item; quantize to positive sub-unit thousandths."""
    rng = random.Random(case["seed"])
    for _ in range(case["count"]):
        sample = rng.random() if case["family"] == "uniform" else rng.weibullvariate(0.4, 1.5)
        yield Fraction(max(1, min(999, round(sample * 1000))), 1000)


def _invalid(reason: str) -> dict:
    return {"is_valid": False, "mean_ratio": 0.0, "worst_ratio": 0.0, "outputs": {"reason": reason}}


def score_policy(policy: Policy, cases: list[Stream]) -> dict:
    """Only the simulator owns loads, closing decisions and the volume bound."""
    if not cases:
        return _invalid("no_streams")

    ratios = []
    for case in cases:
        try:
            result = simulate(items(case), partial(checked_placement, policy))
        except Exception as error:
            return _invalid(f"invalid_placement:{type(error).__name__}")
        ratios.append(result.ratio)
    return {
        "is_valid": True,
        "mean_ratio": float(sum(ratios) / len(ratios)),
        "worst_ratio": float(min(ratios)),
        "outputs": {"reason": None, "stream_count": len(ratios)},
    }


def score_code(code: str, cases: list[Stream]) -> dict:
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except Exception as error:
        return _invalid(f"candidate_load_failed:{type(error).__name__}")
    policy = namespace.get("place_item")
    if not callable(policy):
        return _invalid("missing_place_item")
    return score_policy(policy, cases)


def evaluate(code: str) -> dict:
    """Search sees only training cases and the two-argument policy."""
    return score_code(code, training_cases())


def reference_cases(root: str) -> list[Stream]:
    return training_cases()


def reference_interact(
    cases: list[Stream], workspace: str, entry: str, entrypoint: str
) -> list[list[int | None]]:
    """Drive the policy in a separate interpreter, never sending the stream specs."""
    if entrypoint != "place_item":
        raise ValueError("online bin covering requires place_item")
    # Pass only the worker source, not a path into the pinned reference bundle.
    worker = Path(__file__).with_name("covering_engine").joinpath("policy.py").read_text("utf-8")
    traces: list[list[int | None]] = []
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", worker, entry], cwd=workspace,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
    ) as proc:
        requests, responses = proc.stdin, proc.stdout
        assert requests is not None and responses is not None

        def ask(item: Fraction, loads: tuple[Fraction, ...]) -> int | None:
            snapshot = [value.as_integer_ratio() for value in (item, *loads)]
            print(json.dumps(snapshot), file=requests, flush=True)
            line = responses.readline(64)
            if not line.endswith("\n"):
                raise ValueError("missing or oversized placement from place_item")
            decision = json.loads(line)
            traces[-1].append(decision)
            return decision

        try:
            for case in cases:
                traces.append([])
                simulate(items(case), ask)
            requests.close()
            if responses.read(1) or proc.wait() != 0:
                raise ValueError("unexpected worker output or exit")
        finally:
            if proc.poll() is None:
                proc.kill()
    return traces


def reference_score(root: str, cases: list[Stream], outputs: list[object]) -> dict:
    """Recompute the entire public score from one decision per item, never claimed loads."""
    expected = training_cases()
    if (
        type(cases) is not list
        or cases != expected
        or any(
            type(c) is not dict or type(c["family"]) is not str
            or type(c["seed"]) is not int or type(c["count"]) is not int
            for c in cases
        )
        or type(outputs) is not list
        or len(outputs) != len(expected)
    ):
        return {"is_valid": False, "score": 0.0, "reason": "unexpected_cases_or_outputs"}
    decisions = []
    for case, trace in zip(expected, outputs, strict=True):
        if type(trace) is not list or len(trace) != case["count"]:
            return {"is_valid": False, "score": 0.0, "reason": "wrong_decision_count"}
        decisions.extend(trace)
    replay = iter(decisions)
    verdict = score_policy(lambda item, loads: next(replay), expected)
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["mean_ratio"],
        "reason": verdict["outputs"]["reason"],
    }
