"""Offline generation-zero prompt inspection through the public CLI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli

EXAMPLES = Path(__file__).resolve().parents[1] / "libreevolve" / "problems" / "examples"


@pytest.fixture(autouse=True)
def offline_only(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("prompt inspection must not start evaluation or construct or call a backend")

    monkeypatch.chdir(tmp_path)
    for target in (
        "libreevolve.cli.evolve",
        "libreevolve.core.loop.build_llm",
        "libreevolve.llm.ensemble.build_llm",
        "libreevolve.llm.ensemble.LLMEnsemble.generate",
        "libreevolve.llm.codex_cli.CodexCLIBackend.__init__",
    ):
        monkeypatch.setattr(target, forbidden)
    yield
    assert not (tmp_path / "runs").exists()


def _inspect(problem: Path, *args: str):
    return CliRunner().invoke(cli, ["inspect-prompt", str(problem), *args])


@pytest.mark.parametrize("name", ["bin_packing", "workspace_math"])
def test_generation_zero_json_contract(name):
    problem = EXAMPLES / name
    result = _inspect(problem, "--json")
    assert result.exit_code == 0, result.output
    assert result.output == _inspect(problem, "--generation", "0", "--json").output
    report = json.loads(result.output)
    assert set(report) == {
        "schema", "generation", "sections", "token_count_policy", "provider_token_counter",
        "max_estimated_tokens", "template_literal_chars_before_cap", "section_chars_before_cap",
        "prompt_chars_before_cap", "estimated_tokens_before_cap", "provider_tokens_before_cap",
        "prompt_chars", "estimated_tokens", "provider_tokens", "final_tokens_fit", "packing",
        "final_truncated", "final_truncated_sections", "holdout_guard",
    }
    assert report["final_truncated_sections"] == {}
    assert report["schema"] == "libreevolve.cli_inspect_prompt.v1"
    assert report["generation"] == 0
    assert report["holdout_guard"] == "not_active"
    assert report["token_count_policy"] == "heuristic_chars_per_token"
    assert report["provider_tokens"] is report["provider_token_counter"] is None
    assert report["packing"] == {"status": "not_configured", "decisions": []}
    sections = report["sections"]
    assert {"task", "context", "parent_code", "inspirations", "mutation_instructions"} <= set(sections)
    assert sections["parent_code"]["chars"] > 0
    for section in sections.values():
        assert set(section) == {
            "chars", "rendered_estimate_chars", "occurrences", "estimated_tokens", "provider_tokens"
        }
        assert section["estimated_tokens"] == (section["chars"] + 3) // 4
        assert section["provider_tokens"] is None
    rendered = sum(section["rendered_estimate_chars"] for section in sections.values())
    assert report["section_chars_before_cap"] == rendered
    assert report["prompt_chars"] == rendered + report["template_literal_chars_before_cap"]


@pytest.fixture
def problem(tmp_path):
    root = tmp_path / "problem"
    for folder in ("initial_programs", "held_out", "context"):
        (root / folder).mkdir(parents=True)
    (root / "task_description.txt").write_text("Improve private_task_marker.", encoding="utf-8")
    (root / "metrics.yaml").write_text(
        "metrics: [{name: score, primary: true, bounds: [0, 1]}]\n", encoding="utf-8"
    )
    (root / "validate.py").write_text("raise AssertionError('do not run')", encoding="utf-8")
    (root / "initial_programs" / "seed.py").write_text("private_seed_marker = 1\n", encoding="utf-8")
    (root / "context" / "notes.md").write_text("private_context_marker " * 200, encoding="utf-8")
    (root / "held_out" / "private_case.txt").write_text("private_case_marker " * 5, encoding="utf-8")
    (root / "config.yaml").write_text("prompt_max_estimated_tokens: 4000\n", encoding="utf-8")
    return root


def test_final_cap_reports_required_sections_without_packing(problem):
    (problem / "config.yaml").write_text(
        "prompt_variant_semantic_policy: compatibility\nprompt_variants:\n"
        "  - '{task} {parent_code} {mutation_instructions}'\nprompt_max_chars: 10\n",
        encoding="utf-8",
    )
    result = _inspect(problem, "--json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["packing"]["decisions"] == []
    assert report["final_truncated"] and report["prompt_chars"] == 10
    assert report["sections"]["task"]["chars"] > 10
    assert all(section["rendered_estimate_chars"] > 0 for section in report["sections"].values())
    assert report["final_truncated_sections"] == {
        "task": "partial", "parent_code": "removed", "mutation_instructions": "removed",
    }
    text = _inspect(problem)
    assert text.exit_code == 0, text.output
    for name, status in report["final_truncated_sections"].items():
        assert f"Final cap: {name}: {status}" in text.output
    assert "private_" not in result.output + text.output


@pytest.mark.parametrize("anchor", ["", "\\n[TASK]"])
def test_middle_cap_counts_formatted_occurrences_and_preserved_tail(problem, anchor):
    template = "{{start}}{task:.3}{mutation_instructions}{task}" + anchor + "{parent_code:.8}"
    (problem / "config.yaml").write_text(
        "prompt_variant_semantic_policy: compatibility\nprompt_max_chars: 200\n"
        f'prompt_variants: ["{template}"]\n', encoding="utf-8",
    )
    result = _inspect(problem, "--json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["final_truncated_sections"] == {
        "mutation_instructions": "partial", **({"task": "partial"} if anchor else {}),
    }


def test_profile_overrides_budget_and_displays_packing_without_source(problem, tmp_path):
    initial = _inspect(problem, "--json")
    assert initial.exit_code == 0, initial.output
    before = json.loads(initial.output)
    assert before["holdout_guard"] == "passed"
    assert before["max_estimated_tokens"] == 4000
    assert not before["final_truncated"]
    profile = tmp_path / "short.yaml"
    profile.write_text("prompt_max_estimated_tokens: 50\n", encoding="utf-8")
    args = ["--config", str(profile)]
    result = _inspect(problem, *args, "--json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["max_estimated_tokens"] == 50
    assert report["final_truncated"] is True
    assert report["prompt_chars"] <= 200 < report["prompt_chars_before_cap"]
    decision = next(d for d in report["packing"]["decisions"] if d["name"] == "context")
    assert set(decision) == {"name", "action", "original_chars", "replacement_chars", "rendered_chars_after"}
    assert decision["original_chars"] == before["sections"]["context"]["chars"]
    assert decision["replacement_chars"] == report["sections"]["context"]["chars"]
    text = _inspect(problem, *args)
    assert text.exit_code == 0, text.output
    assert "Holdout guard: passed" in text.output
    assert "context: omit_optional_section" in text.output
    assert "truncated: True" in text.output
    for name, section in report["sections"].items():
        assert f"{name}: {section['chars']} chars, {section['estimated_tokens']} estimated tokens" in text.output
    assert "private_" not in initial.output + result.output + text.output


@pytest.mark.parametrize("args", [[], ["--json"]])
def test_guard_failure_does_not_print_prompt_or_findings(problem, tmp_path, args):
    profile = tmp_path / "guard.yaml"
    profile.write_text("prompt_holdout_labels: [private_task_marker]\n", encoding="utf-8")
    result = _inspect(problem, "--config", str(profile), *args)
    assert result.exit_code == 1
    assert "Holdout guard blocked" in result.output
    assert "private_" not in result.output
    assert "sections" not in result.output


def test_guard_checks_profile_template_against_held_out_partition(problem, tmp_path):
    profile = tmp_path / "template.yaml"
    profile.write_text(
        "prompt_variant_semantic_policy: compatibility\nprompt_variants:\n"
        "  - '" + "private_case_marker " * 5 + "{task} {parent_code} {mutation_instructions}'\n",
        encoding="utf-8",
    )
    result = _inspect(problem, "--config", str(profile), "--json")
    assert result.exit_code == 1
    assert "Holdout guard blocked" in result.output
    assert "private_" not in result.output


def test_invalid_profile_and_unsupported_generation(problem, tmp_path):
    profile = tmp_path / "invalid.yaml"
    profile.write_text("private_unknown_field: 123\n", encoding="utf-8")
    result = _inspect(problem, "--config", str(profile), "--json")
    assert result.exit_code == 1
    assert "configuration" in result.output
    assert "private_" not in result.output
    assert _inspect(problem, "--generation", "1").exit_code == 2
