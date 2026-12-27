"""Probability and prompt visibility of failed inspiration draws."""

import json
from pathlib import Path

import pytest

from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.population.negative_failure_memory import (
    NegativeFailureMemory, NegativeSamplingPolicy,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def memory(selection="seeded_random", **kwargs):
    policy = NegativeSamplingPolicy(enabled=True, selection=selection, max_examples=2, **kwargs)
    result = NegativeFailureMemory(policy)
    for i in range(3):
        assert result.record({"mutation_text": f"x={i}", "program_id": f"bad-{i}",
                              "error": f"ValueError: private feedback {i}"}) == "added"
    return result


def build(mem, template=DEFAULT_TEMPLATE):
    parent = Program(id="parent", code="x=1", fitness=0.5)
    inspiration = Program(id="good", code="x=2", fitness=0.8)
    problem = Problem(name="toy", task_description="Improve.",
                      metrics=[{"name": "score", "primary": True, "bounds": [0, 1]}],
                      primary_metric="score", primary_bounds=(0, 1),
                      validate_path=Path("validate.py"), initial_programs=["x=1"],
                      problem_dir=Path("."))
    sampler = PromptSampler()
    prompt = sampler.build(parent, [inspiration], problem, "", template=template,
                           negative_failure_memory=mem)
    return prompt, sampler.last_metadata["negative_failure_sampling"]


def test_uniform_sample_probability_and_render_cap():
    mem = memory(max_prompt_chars=150)
    attempts = mem.sample()
    rendered = mem.render(attempts)
    diag = mem.prompt_metadata(attempts, rendered)["selection_diagnostic"]
    assert diag["schema"] == "libreevolve.negative_failure_selection.v1"
    assert diag["population_size"] == 3
    assert diag["sample_size"] == 2
    assert diag["ordered_sample_probability_exact"] == "1/6"
    assert [x["inclusion_probability_exact"] for x in diag["sampled"]] == ["2/3", "2/3"]
    assert [x["shown"] for x in diag["sampled"]] == [True, False]
    assert "private feedback" not in json.dumps(diag)


@pytest.mark.parametrize("selection", ["recent", "frequent", "relevance"])
def test_deterministic_ranking(selection):
    mem = memory(selection)
    attempts = mem.sample({"main.py": "x"})
    diag = mem.prompt_metadata(attempts, mem.render(attempts))["selection_diagnostic"]
    assert diag["ordered_sample_probability_exact"] == "1/1"
    assert all(x["inclusion_probability_exact"] == "1/1" for x in diag["sampled"])
    assert all(x["shown"] for x in diag["sampled"])


def test_mixed_context_snapshot_replay_and_heldout():
    mem = memory(seed=17)
    assert mem.record({"mutation_text": "held_out secret", "error": "failure"}) == "held_out_excluded"
    state = mem.snapshot()
    copy = NegativeFailureMemory.restore(state, mem.policy)
    for _ in range(4):
        prompt, metadata = build(mem)
        other_prompt, other_metadata = build(copy)
        assert prompt == other_prompt
        assert metadata == other_metadata
        assert "x=2" in prompt
        assert metadata["selection_diagnostic"]["population_size"] == 3
        assert "held_out secret" not in json.dumps(metadata)
        assert "private feedback" not in json.dumps(metadata)
    assert mem.snapshot() == copy.snapshot()


def test_discarded_preview_does_not_draw():
    mem = memory()
    before = mem.snapshot()
    _, metadata = build(mem, DEFAULT_TEMPLATE.replace("{recent_failures}", ""))
    assert mem.snapshot() == before
    diag = metadata["selection_diagnostic"]
    assert diag["sample_size"] == 0
    assert diag["ordered_sample_probability_exact"] is None
    assert diag["sampled"] == []
