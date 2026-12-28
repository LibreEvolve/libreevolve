from dataclasses import replace

import pytest

from libreevolve.core.context_pruner import ContextBlock, select_context, redundancy


def block(identifier, text, kind="history", generation=0, **kwargs):
    return ContextBlock(identifier, text, kind, generation, **kwargs)


def test_redundancy_and_malformed_python_fallback():
    lexical, structural = redundancy("x = a + b", "x = a + b")
    assert lexical == 1 and structural == 1
    lexical, structural = redundancy("x = a + b", "y = c + d")
    assert structural == 1 and lexical < 1
    lexical, structural = redundancy("x = a + b", "x = (")
    assert 0 < lexical < 1 and structural is None
    assert redundancy("", "") == (0, None)


def test_stale_repeats_superseded_and_improvement_evidence():
    items = [
        block("rule", "required instruction", "instruction"),
        block("inv", "invariant", "invariant"),
        block("old-error", "same error", "feedback", 1),
        block("new-error", "same error", "feedback", 19),
        block("distinct", "different error", "feedback", 19),
        block("stale", "intermediate code", generation=1, superseded=True),
        block("improved", "useful intermediate", generation=1, superseded=True, improved_generation=18),
        block("unknown", "unconfirmed intermediate", generation=1),
    ]
    result = select_context("parent", items, generation=20, stale_after=5, optional_budget=1000)
    assert result.kept_ids == ("rule", "inv", "new-error", "distinct", "improved", "unknown")
    assert result.reason_counts == {"stale_repeat": 1, "superseded": 1, "budget": 0}
    assert "same error" not in repr(result)


def test_budget_preserves_required_and_recent_feedback_and_ties_are_stable():
    items = [block("rule", "a" * 100, "instruction"),
             block("first", "alpha", generation=2),
             block("second", "bravo", generation=2),
             block("feedback", "novel", "feedback", 4)]
    result = select_context("", items, generation=4, stale_after=3, optional_budget=10)
    assert result.kept_ids == ("rule", "first", "feedback")
    assert result.reason_counts["budget"] == 1
    assert select_context("", items, generation=4, stale_after=3, optional_budget=0).kept_ids == ("rule",)


def test_long_horizon_bounded_with_breakthroughs():
    history = [block("rule", "keep task", "instruction")]
    for generation in range(65):
        history.append(block(f"error-{generation}", "same failure", "feedback", generation))
        history.append(block(f"detail-{generation}", f"implementation {generation}",
                             generation=generation, superseded=True,
                             improved_generation=generation if generation % 13 == 0 else None))
        if generation % 13 == 0:
            history.append(block(f"breakthrough-{generation}", f"new insight {generation}",
                                 "feedback", generation))
        result = select_context("def parent(): pass", history, generation=generation,
                                stale_after=5, optional_budget=100)
        selected = [item for item in history if item.identifier in result.kept_ids]
        assert sum(len(item.text) for item in selected if item.kind != "instruction") <= 100
        assert "rule" in result.kept_ids
        assert f"error-{generation}" in result.kept_ids
        if generation % 13 == 0:
            assert f"breakthrough-{generation}" in result.kept_ids
        assert sum(result.reason_counts.values()) == len(history) - len(selected)


def test_input_validation():
    item = block("x", "text")
    for kwargs in ({"generation": -1}, {"stale_after": 0}, {"optional_budget": -1}):
        options = dict(generation=1, stale_after=2, optional_budget=10)
        options.update(kwargs)
        with pytest.raises(ValueError):
            select_context("", [item], **options)
    with pytest.raises(ValueError):
        select_context("", [item, item], generation=1, stale_after=2, optional_budget=10)
    with pytest.raises(ValueError):
        select_context("", [replace(item, generation=2)], generation=1, stale_after=2, optional_budget=10)


def test_redundancy_changes_packing_order():
    items = [block("duplicate", "x = a + b", "inspiration"),
             block("novel", "raise RuntimeError", "inspiration")]
    result = select_context("x = a + b", items, generation=0, stale_after=3,
                            optional_budget=len("raise RuntimeError"))
    assert result.kept_ids == ("novel",)
    assert result.reason_counts["budget"] == 1
