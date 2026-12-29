"""Offline explicit-context role selection, shared budgets and history evidence."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.loop as loop
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.prompt import PromptSampler, PromptTemplateError
from libreevolve.core.prompt_inspection import inspect_assembled_prompt
from libreevolve.population.program import Program
from libreevolve.problems.context_loader import load_context_files
from libreevolve.problems.context_retrieval import ContextRetrievalPolicy
from libreevolve.problems.loader import Problem
from tests.core.test_loop_characterization import _config, _problem
from tests.core.test_prompt_context_mode_loop import _PromptRecordingLLM

REPORT = "explicit_context_source_role_report"
BACKGROUND = "background_references"


@pytest.fixture
def problem(tmp_path: Path) -> Problem:
    problem = _problem(tmp_path)
    folder = problem.problem_dir / "context"
    folder.mkdir()
    files = {
        "a.md": ("First", BACKGROUND),
        "b.md": ("Second reference", BACKGROUND),
        "c.md": ("Last reference", BACKGROUND),
        "d.md": ("x squared plus y squared", "equations"),
        "e.md": ("Keep the interface", "human_instructions"),
        "f.md": ("Excluded literature excerpt", "literature_pdfs"),
        "g.md": ("No assigned role", None),
    }
    for name, (text, _) in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    roles = {name: role for name, (_, role) in files.items() if role}
    (folder / "context.yaml").write_text(yaml.safe_dump({"source_roles": roles}), encoding="utf-8")
    problem.context_files, problem.context_sources, _ = load_context_files(problem.problem_dir)
    return problem


def _prompt(problem: Problem, sampler: PromptSampler, **policy: object) -> str:
    return sampler.build(Program(code="x=1\n"), [], problem, "", context_policy=policy)


@pytest.mark.parametrize("settings", [
    {"explicit_context_roles": "equations"},
    {"explicit_context_roles": ["equations", "equations"]},
    {"explicit_context_roles": ["unknown"]},
    {"explicit_context_roles": [[]]},
    {"explicit_context_role_max_chars": []},
    {"explicit_context_role_max_chars": {"unknown": 3}},
    {"explicit_context_role_max_chars": {BACKGROUND: True}},
    {"explicit_context_role_max_chars": {BACKGROUND: -1}},
    {"explicit_context_role_max_estimated_tokens": {BACKGROUND: 0.5}},
])
def test_invalid_policy_rejected_by_both_entry_points(settings: dict) -> None:
    with pytest.raises(ConfigError, match="explicit_context_role"):
        Config(**settings)
    with pytest.raises(PromptTemplateError, match="explicit_context_role"):
        PromptSampler(**settings)


def test_allowlist_omits_untagged_and_disallowed_before_source_limit(problem: Problem) -> None:
    baseline = _prompt(problem, PromptSampler())
    assert all(text in baseline for text in problem.context_files.values())
    sampler = PromptSampler(explicit_context_roles=["equations", "human_instructions"])
    prompt = _prompt(problem, sampler, context_source_limit=2)
    assert "x squared plus y squared" in prompt and "Keep the interface" in prompt
    assert "Excluded literature excerpt" not in prompt and "No assigned role" not in prompt
    assert sampler.last_metadata["context_order"] == ["d.md", "e.md"]
    report = sampler.last_metadata[REPORT]
    assert report["unassigned"]["omitted"] == report["literature_pdfs"]["omitted"] == 1
    assert report[BACKGROUND]["omitted"] == 3
    assert report["human_instructions"]["included"] == report["equations"]["included"] == 1


@pytest.mark.parametrize("literature_first", [False, True])
def test_retrieval_uses_same_canonical_source_as_role_filter(
    problem: Problem, literature_first: bool,
) -> None:
    problem.context_files = {"d.md": "x squared"}
    equation = {"path": "d.md", "source_role": {"role": "equations"}}
    literature = {"path": "d.md", "source_role": {"role": "literature_pdfs"}}
    problem.context_sources = [literature, equation] if literature_first else [equation, literature]
    sampler = PromptSampler(
        explicit_context_roles=["equations"],
        context_retrieval=ContextRetrievalPolicy(budget_chars=100),
    )
    prompt = _prompt(problem, sampler)
    assert "Source-Role: equations" in prompt and "Source-Role: literature_pdfs" not in prompt
    assert sampler.last_metadata["context_source_duplicate_paths"] == ["d.md"]
    assert sampler.last_metadata[REPORT]["equations"]["included"] == 1
    assert "literature_pdfs" not in sampler.last_metadata[REPORT]


@pytest.mark.parametrize("ranked", [False, True])
def test_shared_caps_reset_and_retrieval_cannot_reopen_text(problem: Problem, ranked: bool) -> None:
    retrieval = ContextRetrievalPolicy(budget_chars=1000) if ranked else None
    sampler = PromptSampler(
        explicit_context_role_max_chars={BACKGROUND: 10, "literature_pdfs": 0},
        explicit_context_role_max_estimated_tokens={BACKGROUND: 2},
        context_retrieval=retrieval,
    )
    prompt = _prompt(problem, sampler, context_source_limit=3)
    assert '"First"' in prompt and '"Sec"' in prompt and "Second" not in prompt
    assert "Last reference" not in prompt and "x squared plus y squared" in prompt
    assert sampler.last_metadata["context_order"] == ["a.md", "b.md", "d.md"]
    assert sampler.last_metadata[REPORT][BACKGROUND] == {
        "included": 2, "omitted": 1, "truncated": 1, "selected_chars": 8,
        "estimated_tokens": 2, "omitted_chars": 27,
    }
    assert _prompt(problem, sampler, context_source_limit=3) == prompt
    assert problem.context_files["b.md"] == "Second reference"
    assert "Excluded literature excerpt" not in _prompt(problem, sampler)


@pytest.mark.parametrize("limit", [0, 3])
def test_retrieval_respects_source_limit_without_a_role_cap(problem: Problem, limit: int) -> None:
    policy = ContextRetrievalPolicy(budget_chars=1000)
    baseline = PromptSampler(context_retrieval=policy)
    capped = PromptSampler(context_retrieval=policy, explicit_context_role_max_chars={"equations": 1000})
    problem.context_files = {"d.md": "x squared plus y squared"}
    prompt = _prompt(problem, baseline, context_source_max_chars=limit)
    assert _prompt(problem, capped, context_source_max_chars=limit) == prompt
    assert "x squared" not in prompt and ('"x s"' in prompt) == bool(limit)
    assert baseline.last_metadata["context_retrieval"] == capped.last_metadata["context_retrieval"]
    assert baseline.last_metadata[REPORT] == capped.last_metadata[REPORT]
    assert baseline.last_metadata[REPORT]["equations"]["selected_chars"] == limit


def test_role_cap_composes_with_path_order_and_head_tail(problem: Problem) -> None:
    sampler = PromptSampler(explicit_context_role_max_chars={BACKGROUND: 7})
    prompt = _prompt(problem, sampler, context_source_paths=["b.md", "a.md", "c.md"],
                     context_source_max_chars=4, context_source_truncation="head_tail")
    assert '"Sece"' in prompt and '"Fit"' in prompt and "c.md" not in prompt
    assert sampler.last_metadata[REPORT][BACKGROUND]["selected_chars"] == 7
    assert sampler.last_metadata[REPORT][BACKGROUND]["truncated"] == 2


@pytest.mark.parametrize("budget", [4, 2])
def test_retrieval_cites_original_head_tail_spans(problem: Problem, budget: int) -> None:
    text = "AA\nmiddle\nZZ"
    digest = hashlib.sha256(text.encode()).hexdigest()
    problem.context_files = {"a.md": text}
    problem.context_sources = [
        {"path": "a.md", "sha256": digest, "source_role": {"role": BACKGROUND}}
    ]
    problem.task_description = "Find ZZ"
    sampler = PromptSampler(
        explicit_context_role_max_chars={BACKGROUND: 4},
        context_retrieval=ContextRetrievalPolicy(budget_chars=budget),
    )
    prompt = _prompt(problem, sampler, context_source_truncation="head_tail")
    source = sampler.last_metadata["context_retrieval"]["sources"][0]
    assert source["sha256"] == digest and source["sha256_basis"] == "source_bytes"
    assert f"Source-SHA256: {digest}" in prompt
    chunks = source["selected_chunks"] + source["omitted_chunks"]
    chunks.sort(key=lambda chunk: chunk["start_char"])
    assert [(c["start_char"], c["end_char"], c["start_line"], c["end_line"]) for c in chunks] == [
        (0, 2, 1, 1), (10, 12, 3, 3),
    ]
    for chunk in chunks:
        excerpt = text[chunk["start_char"] : chunk["end_char"]]
        assert chunk["chunk_sha256"] == hashlib.sha256(excerpt.encode()).hexdigest()
    assert 'Citation: lines 3-3' in prompt and '"ZZ"' in prompt
    assert ('"AA"' in prompt) == (budget == 4)
    assert sampler.last_metadata[REPORT][BACKGROUND]["selected_chars"] == budget


@pytest.mark.parametrize("budget, selected", [(7, 6), (6, 6), (3, 3)])
def test_retrieval_counts_pdf_page_text_not_separators(
    problem: Problem, budget: int, selected: int,
) -> None:
    problem.context_files = {"paper.pdf": "one\ftwo"}
    problem.context_sources = [{"path": "paper.pdf", "source_role": {"role": "literature_pdfs"}}]
    sampler = PromptSampler(context_retrieval=ContextRetrievalPolicy(budget_chars=budget))
    _prompt(problem, sampler)
    retrieval = sampler.last_metadata["context_retrieval"]
    assert retrieval["ranked"] == (budget == 3)
    assert retrieval["selected_chunk_count"] == selected // 3
    report = sampler.last_metadata[REPORT]["literature_pdfs"]
    assert report["selected_chars"] == selected
    assert report["omitted_chars"] == 6 - selected
    assert report["included"] == 1 and report["omitted"] == 0
    assert report["truncated"] == int(selected < 6)


def test_pdf_role_cap_preserves_page_and_line_coordinates(problem: Problem) -> None:
    text = "A\fB\nmiddle\fskip\nZQ"
    problem.context_files = {"paper.pdf": text}
    problem.context_sources = [{"path": "paper.pdf", "source_role": {"role": "literature_pdfs"}}]
    sampler = PromptSampler(
        context_retrieval=ContextRetrievalPolicy(budget_chars=5),
        explicit_context_role_max_chars={"literature_pdfs": 5},
    )
    prompt = _prompt(problem, sampler, context_source_truncation="head_tail")
    source = sampler.last_metadata["context_retrieval"]["sources"][0]
    assert source["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert source["sha256_basis"] == "loaded_text_utf8"
    assert [
        (c["page"], c["start_line"], text[c["start_char"] : c["end_char"]])
        for c in source["selected_chunks"]
    ] == [(1, 1, "A"), (2, 1, "B\n"), (3, 2, "ZQ")]
    assert "Citation: page 3 lines 2-2" in prompt
    assert sampler.last_metadata[REPORT]["literature_pdfs"]["selected_chars"] == 5


@pytest.mark.parametrize("with_background", [False, True])
def test_unrelated_role_cap_preserves_equation_overlap(
    problem: Problem, with_background: bool,
) -> None:
    problem.task_description = "Find alpha beta"
    problem.context_files = {"d.md": "first\nalpha\nbeta\nfinal\n"}
    if with_background:
        problem.context_files["a.md"] = "background notes"
    policy = ContextRetrievalPolicy(budget_chars=11, chunk_max_lines=2, chunk_overlap_lines=1)
    baseline = PromptSampler(context_retrieval=policy)
    capped = PromptSampler(context_retrieval=policy, explicit_context_role_max_chars={BACKGROUND: 5})
    _prompt(problem, baseline)
    _prompt(problem, capped)
    assert "Citation: lines 2-3" in baseline.last_context_text
    assert capped.last_context_text == baseline.last_context_text
    if not with_background:
        assert capped.last_metadata["context_retrieval"] == baseline.last_metadata["context_retrieval"]


@pytest.mark.parametrize("caps, rendered, distinct", [({}, 12, 9), ({BACKGROUND: 9}, 6, 6)])
def test_overlapping_chunks_spend_budget_but_report_distinct_chars(
    problem: Problem, caps: dict[str, int], rendered: int, distinct: int,
) -> None:
    problem.context_files = {"a.md": "aa\nbb\ncc\ndd\n", "d.md": "Other longer document"}
    problem.task_description = "Find aa bb"
    sampler = PromptSampler(
        explicit_context_role_max_chars=caps,
        context_retrieval=ContextRetrievalPolicy(
            budget_chars=12, chunk_max_lines=2, chunk_overlap_lines=1,
        ),
    )
    _prompt(problem, sampler)
    retrieval = sampler.last_metadata["context_retrieval"]
    assert retrieval["ranked"] and retrieval["selected_chars"] == rendered
    report = sampler.last_metadata[REPORT][BACKGROUND]
    assert report["selected_chars"] == distinct and report["omitted_chars"] == 12 - distinct


@pytest.mark.parametrize("caps", [{}, {BACKGROUND: 100}])
@pytest.mark.parametrize("text", ["aa\nbb\ncc\n", "aa\nbb\ncc\ndd\n"])
def test_ranked_overlap_spends_per_source_allowance(
    problem: Problem, caps: dict[str, int], text: str,
) -> None:
    # The source cap applies even when all distinct characters fit without clipping.
    problem.context_files = {"a.md": text, "d.md": "second"}
    problem.task_description = "Find aa bb"
    sampler = PromptSampler(
        explicit_context_role_max_chars=caps,
        context_retrieval=ContextRetrievalPolicy(
            budget_chars=12, chunk_max_lines=2, chunk_overlap_lines=1,
        ),
    )
    prompt = _prompt(problem, sampler, context_source_max_chars=9)
    retrieval = sampler.last_metadata["context_retrieval"]
    source = retrieval["sources"][0]
    assert sum(chunk["chars"] for chunk in source["selected_chunks"]) == 6
    assert [chunk["start_char"] for chunk in source["omitted_chunks"]] == [3]
    assert prompt.count("Context-Source: a.md") == 1 and '"second"' in prompt
    assert retrieval["selected_chars"] == 12
    report = sampler.last_metadata[REPORT][BACKGROUND]
    assert report["selected_chars"] == 6 and report["omitted_chars"] == len(text) - 6


def test_nonbinding_role_cap_preserves_overlapping_chunks(problem: Problem) -> None:
    problem.context_files = {"a.md": "aa\nbb\ncc\n", "d.md": "Other longer document"}
    problem.task_description = "Find aa bb"
    policy = ContextRetrievalPolicy(budget_chars=12, chunk_max_lines=2, chunk_overlap_lines=1)
    baseline = PromptSampler(context_retrieval=policy)
    capped = PromptSampler(context_retrieval=policy, explicit_context_role_max_chars={BACKGROUND: 1000})
    _prompt(problem, baseline)
    _prompt(problem, capped)
    assert baseline.last_metadata["context_retrieval"]["selected_chars"] == 12
    assert capped.last_context_text == baseline.last_context_text
    assert capped.last_metadata["context_retrieval"] == baseline.last_metadata["context_retrieval"]
    assert capped.last_metadata[REPORT] == baseline.last_metadata[REPORT]
    assert capped.last_metadata[REPORT][BACKGROUND]["truncated"] == 0


@pytest.mark.parametrize("cap, sibling_included", [(12, False), (15, True)])
def test_overlapping_chunks_spend_same_role_siblings_allowance(
    problem: Problem, cap: int, sibling_included: bool,
) -> None:
    problem.context_files = {"a.md": "aa\nbb\ncc\n", "b.md": "dd\n", "d.md": "Other longer document"}
    problem.task_description = "Find aa bb"
    sampler = PromptSampler(
        explicit_context_role_max_chars={BACKGROUND: cap},
        context_retrieval=ContextRetrievalPolicy(
            budget_chars=15, chunk_max_lines=2, chunk_overlap_lines=1,
        ),
    )
    _prompt(problem, sampler)
    assert sampler.last_metadata["context_retrieval"]["selected_chars"] == cap
    assert ("Context-Source: b.md" in sampler.last_context_text) == sibling_included
    report = sampler.last_metadata[REPORT][BACKGROUND]
    assert report["selected_chars"] == cap - 3 and report["truncated"] == 0


def test_ranked_sources_spend_role_budget_in_selection_order(problem: Problem) -> None:
    sampler = PromptSampler(explicit_context_role_max_chars={BACKGROUND: 6})
    prompt = _prompt(problem, sampler, context_source_order_policy="task_term_ranked",
                     context_source_ranking_terms=["second"])
    assert '"Second"' in prompt and "First" not in prompt
    assert "x squared plus y squared" in prompt
    policy = sampler.last_metadata["context_source_content_policy"]
    assert policy["role_max_chars"] == {BACKGROUND: 6}
    assert policy["sources"][0]["path"] == "b.md"
    assert policy["sources"][0]["truncated"]
    assert sampler.last_metadata[REPORT][BACKGROUND]["omitted"] == 2


def test_repeated_context_placeholder_shares_the_cap(problem: Problem) -> None:
    sampler = PromptSampler(explicit_context_role_max_chars={BACKGROUND: 6})
    prompt = sampler.build(Program(code="x=1\n"), [], problem, "",
                           template="{task}\n{context}\n{context}")
    assert prompt.count('"Fir"') == 2 and "First" not in prompt
    assert sampler.last_metadata[REPORT][BACKGROUND]["selected_chars"] == 3


@pytest.mark.parametrize("retrieval", [None, ContextRetrievalPolicy(budget_chars=1000)])
@pytest.mark.parametrize("conversion", ["s", "r", "a"])
def test_formatted_context_reports_only_distinct_emitted_text(
    problem: Problem, retrieval: ContextRetrievalPolicy | None, conversion: str,
) -> None:
    problem.context_files = {"d.md": "x\ny", "e.md": "Keep the interface"}
    sampler = PromptSampler(context_retrieval=retrieval)
    _prompt(problem, sampler)
    # The longer occurrence ends halfway through the JSON escape for the newline.
    converted = {"s": str, "r": repr, "a": ascii}[conversion](sampler.last_context_text)
    precision = converted.index('"x') + 3
    template = f"{{task}}|{{context:>500.1}}|{{context!{conversion}:.{precision}}}"
    prompt = sampler.build(Program(code="x=1\n"), [], problem, "", template=template)
    assert prompt.endswith('"x\\') and "Keep the interface" not in prompt
    report = sampler.last_metadata[REPORT]
    assert report["equations"] == {
        "included": 1, "omitted": 0, "truncated": 1, "selected_chars": 1,
        "estimated_tokens": 1, "omitted_chars": 2,
    }
    assert report["human_instructions"]["omitted"] == 1


@pytest.mark.parametrize("sampler", [
    PromptSampler(variants=["{task}|{context:.1}"]),
    PromptSampler(max_prompt_chars=500),
    PromptSampler(context_retrieval=ContextRetrievalPolicy(budget_chars=0)),
    PromptSampler(variants=["{task}"]),
])
def test_dropped_context_is_not_reported_as_included(problem: Problem, sampler: PromptSampler) -> None:
    prompt = _prompt(problem, sampler)
    assert "Keep the interface" not in prompt
    report = sampler.last_metadata[REPORT]
    assert all(counts["included"] == counts["selected_chars"] == 0 for counts in report.values())
    assert sum(counts["omitted"] for counts in report.values()) == len(problem.context_files)


def test_inspection_and_history_reflect_configured_roles(tmp_path: Path, problem: Problem) -> None:
    roles = ["human_instructions", "equations", BACKGROUND]
    config = _config(tmp_path, "roles", max_generations=2, explicit_context_roles=roles,
                     explicit_context_role_max_chars={BACKGROUND: 5},
                     explicit_context_role_max_estimated_tokens={BACKGROUND: 1},
                     explicit_context_retention_mode="off")
    inspection = inspect_assembled_prompt(problem, config)
    assert inspection["prompt_chars"] < inspect_assembled_prompt(problem, Config())["prompt_chars"]
    llm = _PromptRecordingLLM()
    with patch.object(loop, "build_llm", return_value=llm):
        loop.evolve(problem, config)
    assert len(llm.prompts) == 2
    for prompt in llm.prompts:
        assert '"Firs"' in prompt and "First" not in prompt
        assert "Keep the interface" in prompt and "x squared plus y squared" in prompt
        assert "Excluded literature excerpt" not in prompt and "No assigned role" not in prompt
    run = tmp_path / "runs" / "roles"
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["config"]["explicit_context_roles"] == roles
    assert manifest["config"]["explicit_context_role_max_chars"] == {BACKGROUND: 5}
    assert manifest["config"]["explicit_context_role_max_estimated_tokens"] == {BACKGROUND: 1}
    report = manifest["runtime"]["history"][REPORT]
    assert report["prompt_count"] == 2
    assert report["roles"][BACKGROUND]["truncated"] == 2
    assert report["roles"][BACKGROUND]["selected_chars"] == 8
    assert report["roles"][BACKGROUND]["estimated_tokens"] == 2
    assert report["roles"]["equations"]["included"] == 2
    assert report["roles"]["equations"]["truncated"] == 0
    assert report["roles"]["literature_pdfs"]["omitted"] == 2
    assert "Keep the interface" not in json.dumps(report)
