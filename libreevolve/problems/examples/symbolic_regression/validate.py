"""Score a single arithmetic expression without importing or running the candidate."""

from pathlib import Path

if __package__:
    from .symbolic_expression import score_expression
else:  # The evaluator loads validate.py directly, with its directory on sys.path.
    from symbolic_expression import score_expression

_TRAINING_INPUTS = tuple(i / 2 for i in range(-4, 5))


def _score(code: str, inputs: tuple[float, ...]) -> dict[str, float | bool]:
    samples = [({"x": x}, (x + 1) ** 2) for x in inputs]
    try:
        score = score_expression(code, samples)
    except ValueError:
        return {"is_valid": False, "neg_rmse": -10.0, "simplicity": 0.0}
    return {"is_valid": True, "neg_rmse": score.neg_rmse, "simplicity": score.simplicity}


def evaluate(code: str) -> dict[str, float | bool]:
    """Search uses only the public training grid."""
    return _score(code, _TRAINING_INPUTS)


def evaluate_holdout(code: str) -> dict[str, float | bool]:
    """Report extrapolation separately on a frozen expression, from the bundle only."""
    path = Path(__file__).with_name("held_out") / "inputs.txt"
    inputs = tuple(map(float, path.read_text(encoding="utf-8").split()))
    return _score(code, inputs)
