"""Offline tests for progressive semantic-delta disclosure."""

import pytest

from libreevolve.core.semantic_delta import (
    NO_HYPOTHESIS_TEXT,
    SemanticDeltaError,
    progressive_semantic_delta,
)
from libreevolve.population.program import Program


def program(pid, files, *, valid=True, hypothesis=None):
    return Program(
        id=pid, files=files, primary_file="main.py", fitness=0.5,
        evaluation={"is_valid": valid},
        metadata={"proposal": {"hypothesis": hypothesis}} if hypothesis else {},
    )


def view(parent, child, budget, **kwargs):
    return progressive_semantic_delta(
        parent, child, admission={"admitted": True}, max_tokens=budget,
        token_counter=len, **kwargs,
    )


def test_exact_cutoffs_and_complete_levels():
    parent = program("p", {"main.py": "x=1\n", "z.py": "old\n"})
    child = program("c", {"z.py": "new\n", "main.py": "x=2\n"}, hypothesis="Try a new approach")
    full = view(parent, child, 10000)
    files = view(parent, child, len(full.text) - 1)
    summary = view(parent, child, len(files.text) - 1)
    assert [full.level, files.level, summary.level] == ["hunks", "files", "summary"]
    for result in (full, files, summary):
        assert "p -> c" in result.text
        assert view(parent, child, len(result.text)).level == result.level
        assert result.used_tokens == len(result.text)
    assert "main.py" in files.text and "z.py" in files.text
    assert files.text.index("main.py") < files.text.index("z.py")
    assert "+x=2" in full.text and "+new" in full.text
    omitted = view(parent, child, len(summary.text) - 1)
    assert omitted.level is None and omitted.text == "" and omitted.omission == "over_budget"


def test_missing_hypothesis_bounded_hunks_and_determinism():
    parent = program("p", {"main.py": "old\n", "other.py": "before\n"})
    child = program("c", {"other.py": "after\n", "main.py": "new\n"})
    result = view(parent, child, 10000, max_diff_lines=2)
    assert NO_HYPOTHESIS_TEXT in result.text
    assert "[diff truncated]" in result.text
    assert result == view(parent, child, 10000, max_diff_lines=2)


@pytest.mark.parametrize("valid,admission", [(False, {"admitted": True}), (True, {"admitted": False}), (True, None)])
def test_refuses_ineligible_child(valid, admission):
    parent = program("p", {"main.py": "a"})
    child = program("c", {"main.py": "b"}, valid=valid)
    with pytest.raises(SemanticDeltaError):
        progressive_semantic_delta(parent, child, admission=admission, max_tokens=10000, token_counter=len)


def test_guard_and_sensitive_redaction_at_each_level():
    secret = "sk-" + "A" * 24  # pragma: allowlist secret
    parent = program("p", {"main.py": "old\n"})
    child = program("c", {"main.py": f"new {secret} HOLDOUT_MARKER\n"}, hypothesis=f"try {secret}")
    guard = lambda text: "HOLDOUT_MARKER" not in text
    result = view(parent, child, 10000, text_filter=guard)
    assert result.level == "files" and secret not in result.text and "HOLDOUT_MARKER" not in result.text
    summary = view(parent, child, len(result.text) - 1, text_filter=guard)
    assert summary.level == "summary" and secret not in summary.text
    blocked = view(parent, child, 10000, text_filter=lambda text: False)
    assert blocked.level is None and blocked.text == "" and blocked.omission == "guard"
    child = program("c", {"main.py": "new\n"}, hypothesis="HOLDOUT_MARKER")
    assert view(parent, child, 10000, text_filter=guard).omission == "guard"


def test_validates_budget_and_counter():
    parent = program("p", {"main.py": "a"})
    child = program("c", {"main.py": "b"})
    with pytest.raises(ValueError):
        view(parent, child, -1)
    with pytest.raises(ValueError):
        progressive_semantic_delta(parent, child, admission={"admitted": True}, max_tokens=10, token_counter=lambda _: -1)


def test_guard_can_remove_file_detail_and_counter_need_not_be_monotone():
    parent = program("p", {"main.py": "a"})
    child = program("c", {"main.py": "b", "HOLDOUT_MARKER.py": "data"})
    result = view(parent, child, 10000, text_filter=lambda text: "HOLDOUT_MARKER" not in text)
    assert result.level == "summary" and "HOLDOUT_MARKER" not in result.text
    result = progressive_semantic_delta(
        parent, child, admission={"admitted": True}, max_tokens=1,
        token_counter=lambda text: 1 if "Hunks:" in text else 100,
    )
    assert result.level == "hunks" and result.used_tokens == 1
