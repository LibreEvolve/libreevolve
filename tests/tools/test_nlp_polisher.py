from types import SimpleNamespace

import pytest

from libreevolve.problems.examples.circle_packing import validate
from libreevolve.tools import nlp_polisher


def _sparse_packing(radius=0.05):
    return [
        (0.1 + 0.16 * (index % 6), 0.1 + 0.2 * (index // 6), radius)
        for index in range(26)
    ]


@pytest.mark.parametrize("invalid", ["0.05", True, None])
def test_invalid_start_is_rejected_before_solver(monkeypatch, invalid):
    import scipy.optimize

    def unexpected_solver(*args, **kwargs):
        pytest.fail("solver called for invalid input")

    monkeypatch.setattr(scipy.optimize, "minimize", unexpected_solver)
    circles = _sparse_packing()
    circles[0] = (circles[0][0], circles[0][1], invalid)
    assert not validate.verify(circles)["is_valid"]
    with pytest.raises(ValueError, match="valid 26-circle packing"):
        nlp_polisher.refine_circle_packing(circles)


def test_float_subclass_preserves_verified_value(monkeypatch):
    import scipy.optimize

    class MisleadingFloat(float):
        def __float__(self):
            return 0.4

    def fail(*args, **kwargs):
        raise RuntimeError("solver failed")

    monkeypatch.setattr(scipy.optimize, "minimize", fail)
    circles = _sparse_packing(MisleadingFloat(0.05))
    result = nlp_polisher.refine_circle_packing(circles)
    assert validate.verify(result["circles"])["is_valid"]
    assert result["before_score"] == result["after_score"] == pytest.approx(1.3)


def test_refines_feasible_sparse_packing(monkeypatch):
    import scipy.optimize

    def improve(objective, initial, **kwargs):
        assert kwargs["method"] == "SLSQP"
        assert kwargs["options"]["maxiter"] == 12
        candidate = initial.copy()
        candidate[2::3] = 0.06
        return SimpleNamespace(x=candidate, success=True, status=0, message="ok")

    monkeypatch.setattr(scipy.optimize, "minimize", improve)
    result = nlp_polisher.refine_circle_packing(_sparse_packing(), maxiter=12)

    assert result["termination_reason"] == "completed"
    assert result["before_score"] == pytest.approx(1.3)
    assert result["after_score"] == pytest.approx(1.56)
    assert result["circles"] == _sparse_packing(0.06)
    assert validate.verify(result["circles"])["is_valid"]


def test_solver_failure_returns_verified_original(monkeypatch):
    import scipy.optimize

    def fail(*args, **kwargs):
        raise RuntimeError("solver failed")

    monkeypatch.setattr(scipy.optimize, "minimize", fail)
    original = _sparse_packing()
    result = nlp_polisher.refine_circle_packing(original)

    assert result["termination_reason"] == "solver_failed"
    assert result["circles"] == original
    assert result["before_score"] == result["after_score"] == pytest.approx(1.3)


def test_overlapping_high_score_trial_is_rejected(monkeypatch):
    import scipy.optimize

    def overlap(objective, initial, **kwargs):
        candidate = initial.copy()
        candidate[:] = (0.5, 0.5, 0.4) * 26
        return SimpleNamespace(x=candidate, success=True, status=0, message="ok")

    monkeypatch.setattr(scipy.optimize, "minimize", overlap)
    original = _sparse_packing()
    result = nlp_polisher.refine_circle_packing(original)

    assert result["termination_reason"] == "invalid_trial"
    assert result["circles"] == original
    assert result["after_score"] == pytest.approx(1.3)
    assert not validate.verify([(0.5, 0.5, 0.4)] * 26)["is_valid"]


def test_budget_exhaustion_uses_fake_clock_and_keeps_original(monkeypatch):
    import scipy.optimize

    now = [0.0]

    def clock():
        return now[0]

    def expire(objective, initial, **kwargs):
        now[0] = 2.0
        objective(initial)
        pytest.fail("expired solver call was not interrupted")

    monkeypatch.setattr(scipy.optimize, "minimize", expire)
    original = _sparse_packing()
    result = nlp_polisher.refine_circle_packing(
        original, budget_seconds=1, clock=clock
    )

    assert result["termination_reason"] == "budget_exhausted"
    assert result["circles"] == original
    assert result["before_score"] == result["after_score"] == pytest.approx(1.3)
