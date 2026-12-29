"""Offline checks for the private seed prompt inspector."""
import json
import random
from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.prompt import PromptSampler
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.core.prompt_inspection import inspect_assembled_prompt
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def problem(context="context marker"):
    return Problem(name="test", task_description="Improve solve.", metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                   primary_metric="score", primary_bounds=(0.0, 1.0),
                   validate_path=Path("validate.py"), initial_programs=["x = 1\n"],
                   problem_dir=Path("."), context_files={"notes.md": context})


TEMPLATE = "Literal {task} / {task}\n{context}\n{parent_code}\n{mutation_instructions}"


@pytest.mark.parametrize("template,budget", [(TEMPLATE, None),
    ("Literal {task} {parent_code} {mutation_instructions}", None),
    (TEMPLATE, 400)])
def test_matches_real_sampler(template, budget):
    item = problem("C" * 2000)
    config = Config(prompt_variants=[template], prompt_variant_semantic_policy="compatibility",
                    prompt_max_chars=budget, mutation_mode="diff")
    result = inspect_assembled_prompt(item, config)
    sampler = PromptSampler([template], random.Random(config.seed), max_prompt_chars=budget)
    prompt = sampler.build(Program(id="seed", code=item.initial_programs[0]), [], item, "", mutation_mode="diff")
    report = sampler.last_metadata["section_budget"]
    assert result["prompt_chars"] == len(prompt)
    assert result["template_literal_chars_before_cap"] == report["template_overhead_chars"]
    assert result["sections"] == {s["name"]: {k: s.get(k) for k in (
        "chars", "occurrences", "rendered_estimate_chars", "estimated_tokens", "provider_tokens")}
        for s in report["sections"]}
    assert result["packing"]["decisions"] == [
        {k: d[k] for k in ("name", "action", "original_chars", "replacement_chars", "rendered_chars_after")}
        for d in report["packing"]["decisions"]]
    assert result["token_count_policy"] == report["token_count_policy"]
    assert result["provider_token_counter"] is None
    assert result["max_estimated_tokens"] is None
    assert result["final_tokens_fit"] is None
    assert result["final_truncated"] == sampler.last_metadata["truncated"]
    assert "Improve solve." not in json.dumps(result)
    assert "x = 1" not in json.dumps(result)
    if "{context}" not in template:
        assert "context" not in result["sections"]
    if template == TEMPLATE:
        assert result["sections"]["task"]["occurrences"] == 2


def test_counter_and_local_randomness():
    config = Config(mutation_mode="diff")
    state = random.getstate()
    result = inspect_assembled_prompt(problem(), config, token_counter=lambda s: len(s.split()))
    assert random.getstate() == state
    assert result["provider_tokens"] is not None
    assert all(s["provider_tokens"] is not None for s in result["sections"].values())
    assert inspect_assembled_prompt(problem(), config)["provider_tokens"] is None
    assert inspect_assembled_prompt(problem(), config) == inspect_assembled_prompt(problem(), config)


def test_measured_tokens_can_exceed_limit_without_final_truncation():
    result = inspect_assembled_prompt(
        problem(),
        Config(prompt_max_estimated_tokens=20),
        token_counter=len,
        token_counter_name="fixture-char",
    )

    assert result["token_count_policy"] == "provider_token_counter"
    assert result["provider_token_counter"] == "fixture-char"
    assert result["max_estimated_tokens"] == 20
    assert result["provider_tokens_before_cap"] == result["provider_tokens"] > 20
    assert result["final_truncated"] is False
    assert result["final_tokens_fit"] is False


def test_measured_tokens_at_limit_fit():
    item = problem()
    uncapped = inspect_assembled_prompt(item, Config(), token_counter=len)
    limit = uncapped["provider_tokens"]
    result = inspect_assembled_prompt(
        item,
        Config(prompt_max_estimated_tokens=limit),
        token_counter=len,
        token_counter_name=" fixture-char ",
    )

    assert result["provider_token_counter"] == "fixture-char"
    assert result["max_estimated_tokens"] == result["provider_tokens"] == limit
    assert result["final_tokens_fit"] is True


def test_heuristic_token_limit_packs_optional_context():
    config = Config(
        prompt_variants=[TEMPLATE],
        prompt_variant_semantic_policy="compatibility",
        prompt_max_estimated_tokens=500,
        mutation_mode="diff",
    )
    result = inspect_assembled_prompt(problem("C" * 4000), config)

    assert result["token_count_policy"] == "heuristic_chars_per_token"
    assert result["provider_token_counter"] is None
    assert result["provider_tokens"] is None
    assert result["max_estimated_tokens"] == 500
    assert result["packing"]["status"] == "packed_optional_sections"
    assert [decision["name"] for decision in result["packing"]["decisions"]] == ["context"]
    assert result["estimated_tokens"] <= 500
    assert result["final_truncated"] is False
    assert result["final_tokens_fit"] is True


def test_character_cap_changes_final_measured_token_fit():
    result = inspect_assembled_prompt(
        problem(),
        Config(prompt_max_chars=80, prompt_max_estimated_tokens=100),
        token_counter=len,
    )

    assert result["max_estimated_tokens"] == 100
    assert result["provider_tokens_before_cap"] == result["prompt_chars_before_cap"] > 100
    assert result["provider_tokens"] == result["prompt_chars"] <= 80
    assert result["final_truncated"] is True
    assert result["final_tokens_fit"] is True


def test_guard_blocks_without_exposing_input(capsys):
    marker = "private_holdout_marker_839"
    config = Config(prompt_holdout_labels=[marker])
    with pytest.raises(PromptLeakError) as exc:
        inspect_assembled_prompt(problem(marker), config)
    assert marker not in str(exc.value)
    assert marker not in json.dumps(exc.value.to_record())
    assert marker not in str(capsys.readouterr())
    clean = inspect_assembled_prompt(problem(), config)
    assert clean["holdout_guard"] == "passed"
    assert inspect_assembled_prompt(problem(), Config())["holdout_guard"] == "not_active"


def test_workspace_seed_and_zero_counter():
    from libreevolve.core.candidate import CandidateWorkspace

    item = problem()
    item.initial_workspaces = [CandidateWorkspace({"main.py": "workspace seed\n", "other.py": "other\n"}, "main.py")]
    result = inspect_assembled_prompt(
        item, Config(prompt_max_estimated_tokens=20), token_counter=lambda _: 0
    )
    assert result["estimated_tokens"] > 20
    assert result["provider_tokens_before_cap"] == 0
    assert result["provider_tokens"] == 0
    assert result["final_tokens_fit"] is True
    assert result["sections"]["parent_code"]["provider_tokens"] == 0
    assert result["sections"]["parent_code"]["chars"] > len("workspace seed\n")
    assert "workspace seed" not in json.dumps(result)


def test_invalid_budget_report_fails_closed(monkeypatch):
    import libreevolve.core.prompt_inspection as inspection

    monkeypatch.setattr(inspection, "validate_prompt_section_budget_report", lambda _: {"ok": False})
    with pytest.raises(ValueError, match="invalid prompt section budget report"):
        inspect_assembled_prompt(problem(), Config())


def test_missing_seed_fails():
    item = problem()
    item.initial_programs = []
    with pytest.raises(ValueError, match="seed program"):
        inspect_assembled_prompt(item, Config())


def test_formatted_occurrences_match_sampler_and_literal_overhead():
    item = problem()
    item.initial_programs = ["long seed " * 100]
    template = "Start {{literal}} {task:1000}|{task:.3}|{parent_code:.1}|{parent_code:>12}|{mutation_instructions} End"
    config = Config(prompt_variants=[template], prompt_variant_semantic_policy="compatibility", mutation_mode="diff")
    result = inspect_assembled_prompt(item, config)
    sampler = PromptSampler([template], random.Random(config.seed))
    prompt = sampler.build(Program(id="seed", code=item.initial_programs[0]), [], item, "", mutation_mode="diff")
    report = sampler.last_metadata["section_budget"]
    sections = {section["name"]: section for section in report["sections"]}
    assert sections["task"]["formatted_occurrence_chars"] == [1000, 3]
    assert sections["parent_code"]["formatted_occurrence_chars"] == [1, sections["parent_code"]["chars"]]
    assert result["sections"]["task"]["rendered_estimate_chars"] == 1003
    assert result["sections"]["parent_code"]["rendered_estimate_chars"] == 1 + sections["parent_code"]["chars"]
    assert result["template_literal_chars_before_cap"] == len("Start {literal} |||| End")
    assert result["section_chars_before_cap"] + result["template_literal_chars_before_cap"] == len(prompt)


def test_formatted_occurrence_validation_and_legacy_report():
    from libreevolve.core.prompt import validate_prompt_section_budget_report

    sampler = PromptSampler()
    sampler.build(Program(id="seed", code="x = 1\n"), [], problem(), "", mutation_mode="diff")
    report = sampler.last_metadata["section_budget"]
    assert validate_prompt_section_budget_report(report)["ok"]
    section = report["sections"][0]
    deltas = section.pop("formatted_occurrence_deltas")
    assert validate_prompt_section_budget_report(report)["ok"]
    section["formatted_occurrence_deltas"] = deltas
    plain = section.pop("plain_occurrences")
    assert not validate_prompt_section_budget_report(report)["ok"]
    lengths = section.pop("formatted_occurrence_chars")
    section.pop("formatted_occurrence_deltas")
    assert validate_prompt_section_budget_report(report)["ok"]
    section["plain_occurrences"] = plain
    section["formatted_occurrence_chars"] = [sum(lengths) + 1]
    assert not validate_prompt_section_budget_report(report)["ok"]


def test_required_packing_count_uses_formatted_optional_and_required_fields():
    from libreevolve.core.prompt import _required_prompt_chars_with_overhead

    template = "{task:10}|{context:.1}|{parent_code:.1}|{mutation_instructions}"
    values = {"task": "hi", "context": "x" * 1000,
              "parent_code": "y" * 1000, "mutation_instructions": "go"}
    rendered = template.format(**values)
    assert _required_prompt_chars_with_overhead(
        template, values, rendered_chars=len(rendered)
    ) == len(rendered) - 1


def test_proposal_metadata_changes_default_prompt_under_tight_cap():
    item = problem()
    config = Config(mutation_mode="diff", prompt_max_chars=1800, capture_proposal_metadata=True)
    sampler = PromptSampler(rng=random.Random(config.seed), max_prompt_chars=config.prompt_max_chars)
    prompt = sampler.build(
        Program(id="seed", code=item.initial_programs[0]), [], item, "",
        mutation_mode="diff", capture_proposal_metadata=True,
    )
    report = sampler.last_metadata["section_budget"]
    instructions = next(s for s in report["sections"] if s["name"] == "mutation_instructions")
    result = inspect_assembled_prompt(item, config)
    assert result["sections"]["mutation_instructions"]["chars"] == instructions["chars"]
    assert result["packing"]["status"] == report["packing_status"]
    assert result["prompt_chars"] == len(prompt)
    assert result["final_truncated"] == sampler.last_metadata["truncated"] is True
    config.capture_proposal_metadata = False
    assert not inspect_assembled_prompt(item, config)["final_truncated"]


@pytest.mark.parametrize("fields,changed_chars,code", [
    ("{task}", 80, "section_estimated_tokens_mismatch"),
    ("{task}", 7, "section_rendered_estimate_mismatch"),
    ("{task:.2}|{task}|{task:12}", 7, "section_rendered_estimate_mismatch"),
    ("{task:.2}", 80, "section_estimated_tokens_mismatch"),
    ("{task!s}", 7, "section_rendered_estimate_mismatch"),
    ("{task:.8}", 7, "section_rendered_estimate_mismatch"),
    ("{task:>1}", 7, "section_rendered_estimate_mismatch"),
    ("{task:.2}", 7, "section_rendered_estimate_mismatch"),
    ("{task:12}", 7, "section_rendered_estimate_mismatch"),
    pytest.param("{task:.2}", 10**400, "section_estimated_tokens_mismatch", id="huge-count"),
])
def test_rejects_changed_raw_section_length(fields, changed_chars, code):
    from libreevolve.core.prompt import validate_prompt_section_budget_report

    item = problem()
    item.task_description = "abcdefgh"
    sampler = PromptSampler([fields + " {parent_code} {mutation_instructions}"])
    sampler.build(Program(id="seed", code="x = 1\n"), [], item, "", mutation_mode="diff")
    report = sampler.last_metadata["section_budget"]
    assert validate_prompt_section_budget_report(report)["ok"]
    task = next(s for s in report["sections"] if s["name"] == "task")
    assert task["chars"] == 8
    task["chars"] = changed_chars
    validation = validate_prompt_section_budget_report(report)
    assert not validation["ok"]
    assert code in {issue["code"] for issue in validation["issues"]}


@pytest.mark.parametrize("deltas", [None, [], [True], [0.0], [1], [0, 0]])
def test_rejects_invalid_occurrence_deltas(deltas):
    from libreevolve.core.prompt import validate_prompt_section_budget_report

    sampler = PromptSampler(["{task!s} {parent_code} {mutation_instructions}"])
    sampler.build(Program(id="seed", code="x = 1\n"), [], problem(), "", mutation_mode="diff")
    report = sampler.last_metadata["section_budget"]
    task = next(s for s in report["sections"] if s["name"] == "task")
    task["formatted_occurrence_deltas"] = deltas
    assert not validate_prompt_section_budget_report(report)["ok"]
