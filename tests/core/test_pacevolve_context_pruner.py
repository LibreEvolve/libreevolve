from dataclasses import replace
from pathlib import Path

import pytest

from libreevolve.core.context_pruner import ContextBlock, select_context, redundancy
from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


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


def test_long_horizon_rendered_prompts_keep_required_and_fresh_context():
    instruction = block("required-instruction", "REQ_INSTRUCTION\n", "instruction")
    invariant = block("required-invariant", "REQ_INVARIANT\n", "invariant")
    history = [instruction, invariant]
    detail_id = "superseded-detail"
    detail_marker = "DETAIL_0042"
    improvement_generation = 20
    sampler = PromptSampler()
    parent = Program(id="synthetic-parent", code="def solve():\n    return 1\n", fitness=0.5)
    problem = Problem(
        name="context-pruner-horizon",
        task_description="Improve the synthetic solve function.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["def solve():\n    return 1\n"],
        problem_dir=Path("."),
    )

    def render(blocks, generation):
        selection = select_context(
            parent.code,
            blocks,
            generation=generation,
            stale_after=5,
            optional_budget=100,
        )
        extra_context = "".join(
            item.text for item in blocks if item.identifier in selection.kept_ids
        )
        prompt = sampler.build(
            parent, [], problem, extra_context=extra_context, template=DEFAULT_TEMPLATE
        )
        return prompt, selection, extra_context

    required_context = instruction.text + invariant.text
    required_prompt, _, _ = render([instruction, invariant], generation=0)
    observed_detail_ages = []
    for generation in range(65):
        history.append(
            block(f"feedback-{generation:02d}", "FEEDBACK\n", "feedback", generation)
        )
        if generation == improvement_generation:
            history.append(
                block(
                    detail_id,
                    f"{detail_marker}\n",
                    "history",
                    generation,
                    superseded=True,
                    improved_generation=improvement_generation,
                )
            )

        prompt, selection, extra_context = render(history, generation)
        growth = len(prompt) - len(required_prompt)
        optional_chars = sum(
            len(item.text)
            for item in history
            if item.identifier in selection.kept_ids
            and item.kind not in {"instruction", "invariant"}
        )
        assert 0 <= growth <= 100
        assert growth == optional_chars
        assert prompt.replace(extra_context, required_context, 1) == required_prompt
        assert prompt.count("REQ_INSTRUCTION") == 1
        assert prompt.count("REQ_INVARIANT") == 1
        assert f"feedback-{generation:02d}" in selection.kept_ids
        assert "FEEDBACK" in prompt
        assert optional_chars <= 100

        if improvement_generation <= generation <= improvement_generation + 5:
            detail_visible = detail_id in selection.kept_ids
            observed_detail_ages.append(detail_visible)
            if generation < improvement_generation + 5:
                assert detail_marker in prompt
            else:
                assert detail_marker not in prompt
        if generation == improvement_generation + 5:
            assert observed_detail_ages == [True] * 5 + [False]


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
