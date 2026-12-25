"""Regression checks against the rendered prompt, including custom templates."""

from pathlib import Path

import pytest

from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.population.negative_failure_memory import (
    NEGATIVE_SAMPLING_HEADER,
    NegativeFailureMemory,
    NegativeSamplingPolicy,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def _memory(**kwargs) -> NegativeFailureMemory:
    policy = NegativeSamplingPolicy(
        enabled=True, seed=44, selection="seeded_random", max_examples=1, **kwargs
    )
    memory = NegativeFailureMemory(policy)
    for i in range(5):
        memory.record({
            "program_id": f"failed-{i}",
            "mutation_text": f"x = {i}",
            "error": f"IndexError: unique feedback {i}",
            "is_valid": False,
        })
    return memory


def _build(memory=None, *, max_chars=None, **kwargs):
    sampler = PromptSampler(max_prompt_chars=max_chars)
    parent = Program(id="p", files={"main.py": "x = 1"}, primary_file="main.py", fitness=0.5)
    problem = Problem(
        name="toy", task_description="Compute the sum.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"), initial_programs=["x = 1"], problem_dir=Path("."),
    )
    prompt = sampler.build(parent, [], problem, "", negative_failure_memory=memory, **kwargs)
    return prompt, sampler.last_metadata.get("negative_failure_sampling")


@pytest.mark.parametrize("slot", [
    "", "{{recent_failures}}", "{recent_failures}\n{recent_failures}",
    "{recent_failures:.2}", "{recent_failures!r}",
])
def test_unusable_failure_slots_preserve_ordinary_text_and_rng(slot):
    memory = _memory(max_prompt_chars=180)
    before = memory.snapshot()
    args = {
        "template": DEFAULT_TEMPLATE.replace("{recent_failures}", slot),
        "recent_failures": [("ordinary failure", -1.0)],
    }
    prompt, metadata = _build(memory, **args)
    assert prompt == _build(**args)[0]
    assert NEGATIVE_SAMPLING_HEADER not in prompt
    assert metadata["sampled"] == []
    assert metadata["sampled_count"] == metadata["rendered_chars"] == 0
    assert memory.snapshot() == before


@pytest.mark.parametrize("slot", ["{recent_failures}", "{recent_failures!s}"])
def test_single_slot_consumes_exactly_one_draw_and_reports_visible_size(slot):
    memory = _memory(max_prompt_chars=180)
    template = DEFAULT_TEMPLATE.replace("{recent_failures}", slot)
    expected = NegativeFailureMemory.restore(memory.snapshot(), memory.policy)
    chosen = expected.sample()
    section = expected.render(chosen)
    assert 0 < len(section) <= memory.policy.max_prompt_chars
    prompt, metadata = _build(memory, template=template)
    assert prompt.count(NEGATIVE_SAMPLING_HEADER) == 1
    assert prompt.replace(section, "") == _build(template=template)[0]
    assert metadata["rendered_chars"] == len(section)
    assert metadata["sampled"][0]["program_ids"] == list(chosen[0].program_ids)
    assert metadata["sampled_count"] == metadata["sample_draws"] == 1
    assert memory.snapshot() == expected.snapshot()


@pytest.mark.parametrize("case", ["disabled", "packed", "no_room"])
def test_hidden_sections_do_not_consume_draws(case):
    memory = _memory(max_prompt_chars=40 if case == "no_room" else 180)
    before = memory.snapshot()
    args = {}
    if case == "disabled":
        args["context_policy"] = {"disabled_sections": ["recent_failures"]}
    elif case == "packed":
        args["max_chars"] = len(_build()[0]) + 95
    prompt, metadata = _build(memory, **args)
    assert NEGATIVE_SAMPLING_HEADER not in prompt
    assert metadata["sampled_count"] == metadata["rendered_chars"] == 0
    assert memory.snapshot() == before


@pytest.mark.parametrize("cap", [1, 2, 3, 4])
def test_tiny_feedback_limit_includes_ellipsis(cap):
    memory = _memory(max_feedback_chars=cap)
    assert all(len(item.feedback_excerpt) == cap for item in memory.attempts())
    restored = NegativeFailureMemory.restore(memory.snapshot(), memory.policy)
    assert restored.snapshot() == memory.snapshot()
