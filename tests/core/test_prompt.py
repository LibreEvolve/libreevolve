"""Offline tests for prompt section budgets, protected notices and failure memory.

Issue #246. No model requests: every prompt here is rendered locally.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

import libreevolve.population.failure_memory as failure_memory_module
from libreevolve.core.prompt import (
    ALPHAEVOLVE_REQUIRED_PROMPT_CHANNELS,
    DEFAULT_TEMPLATE,
    IMMUTABLE_EVALUATOR_NOTICE,
    PROMPT_SECTION_BUDGET_SCHEMA,
    PROTECTED_PROMPT_NOTICES_HEADER,
    PROTECTED_PROMPT_NOTICES_SCHEMA,
    PromptSampler,
    PromptTemplateError,
    prompt_section_drop_order,
    validate_prompt_protected_notices,
    validate_prompt_section_budget_report,
)
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.population.failure_memory import FailureMemory
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

# Synthetic, never-real token used to prove redaction.
FAKE_SECRET = "sk-" + "b" * 24  # pragma: allowlist secret
HOLDOUT_LABEL = "HOLDOUT_CASE_ZETA_0451"
_TEMPLATE = "Task: {task}\nContext:\n{context}\nExtra:\n{extra_context}\n{mutation_instructions}"


def _problem(*, context: str = "", task: str = "Improve solve().") -> Problem:
    return Problem(
        name="prompt-budget",
        task_description=task,
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=Path("."),
        context_files={"notes.md": context} if context else {},
    )


def _parent() -> Program:
    return Program(id="parent", code="x = 1\n", fitness=0.25, metrics={"score": 0.25})


def _word_counter(text: str) -> int:
    return len(text.split())


# -- drop order ---------------------------------------------------------------


def test_drop_order_is_documented_priority_order_and_skips_required_channels():
    order = prompt_section_drop_order(DEFAULT_TEMPLATE)

    assert order == [
        "mutation_mode",
        "recent_failures",
        "inspirations",
        "extra_context",
        "context",
        "parent_feedback",
        "parent_metrics",
        "parent_score",
    ]
    assert not set(order) & ALPHAEVOLVE_REQUIRED_PROMPT_CHANNELS


def test_drop_order_honours_policy_priorities_with_name_tiebreak():
    order = prompt_section_drop_order(
        _TEMPLATE, {"context": 20, "extra_context": 20}
    )

    assert order == ["context", "extra_context"]


def test_packer_omits_sections_in_drop_order():
    sampler = PromptSampler(max_prompt_chars=900)

    sampler.build(
        _parent(),
        [],
        _problem(context="C" * 1500),
        extra_context="E" * 1500,
        template=_TEMPLATE,
    )

    decisions = sampler.last_metadata["section_budget"]["packing"]["decisions"]
    assert [d["name"] for d in decisions] == ["extra_context", "context"]
    assert all(d["action"] == "omit_optional_section" for d in decisions)


# -- section budget report validation -----------------------------------------


def test_section_budget_report_validates_heuristic_packing():
    sampler = PromptSampler(max_prompt_chars=2500)
    sampler.build(
        _parent(),
        [],
        _problem(context="A" * 1000),
        extra_context="B" * 800,
        template=_TEMPLATE,
    )
    report = sampler.last_metadata["section_budget"]

    validation = validate_prompt_section_budget_report(report)

    assert validation == {
        "schema": PROMPT_SECTION_BUDGET_SCHEMA,
        "ok": True,
        "section_budget_ready": True,
        "provider_token_counter_ready": False,
        "section_count": len(report["sections"]),
        "issues": [],
    }
    assert report["packing_status"] == "packed_optional_sections"


def test_section_budget_report_validates_provider_token_counter():
    sampler = PromptSampler(
        max_prompt_estimated_tokens=300,
        prompt_token_counter=_word_counter,
        prompt_token_counter_name="fixture-wordpiece",
    )
    prompt = sampler.build(
        _parent(),
        [],
        _problem(context=" ".join(f"ctx{i}" for i in range(400))),
        extra_context=" ".join(f"extra{i}" for i in range(400)),
        template=_TEMPLATE,
    )

    validation = validate_prompt_section_budget_report(
        sampler.last_metadata["section_budget"]
    )

    assert _word_counter(prompt) <= 300
    assert validation["ok"] is True
    assert validation["provider_token_counter_ready"] is True


def test_section_budget_report_rejects_tampered_records():
    sampler = PromptSampler(max_prompt_chars=10_000)
    sampler.build(_parent(), [], _problem(), extra_context="")
    report = dict(sampler.last_metadata["section_budget"])
    sections = [dict(section) for section in report["sections"]]
    sections[0]["sha256"] = "bad"
    sections[0]["required"] = not sections[0]["required"]
    report["sections"] = sections
    report["section_count"] = 999
    report["required_section_chars"] = 999
    report["packing"] = dict(report["packing"], policy="changed")

    validation = validate_prompt_section_budget_report(report)
    codes = {issue["code"] for issue in validation["issues"]}

    assert validation["ok"] is False
    assert {
        "invalid_section_sha256",
        "section_required_mismatch",
        "section_count_mismatch",
        "required_section_chars_mismatch",
        "packing_policy_mismatch",
    } <= codes


def test_section_budget_report_rejects_required_channel_omission():
    sampler = PromptSampler(max_prompt_chars=900)
    sampler.build(
        _parent(),
        [],
        _problem(context="A" * 1000),
        extra_context="",
        template=_TEMPLATE,
    )
    report = dict(sampler.last_metadata["section_budget"])
    packing = dict(report["packing"])
    forged = dict(packing["decisions"][0], name="task")
    packing["decisions"] = [forged]
    report["packing"] = packing

    codes = {
        issue["code"]
        for issue in validate_prompt_section_budget_report(report)["issues"]
    }

    assert "packing_decision_omits_required_section" in codes


@pytest.mark.parametrize("report", [None, [], "report", 3])
def test_section_budget_report_rejects_non_objects(report):
    validation = validate_prompt_section_budget_report(report)

    assert validation["ok"] is False
    assert validation["issues"][0]["code"] == "invalid_shape"


# -- protected notices --------------------------------------------------------


def test_protected_notice_survives_tight_char_budget_and_final_cap():
    sampler = PromptSampler(
        max_prompt_chars=700,
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    prompt = sampler.build(
        _parent(),
        [],
        _problem(context="C" * 3000),
        extra_context="E" * 3000,
        template=_TEMPLATE,
    )

    assert len(prompt) <= 700
    assert prompt.endswith(
        f"\n{PROTECTED_PROMPT_NOTICES_HEADER}\n{IMMUTABLE_EVALUATOR_NOTICE}\n"
    )
    notices = sampler.last_metadata["protected_notices"]
    assert notices["schema"] == PROTECTED_PROMPT_NOTICES_SCHEMA
    assert notices["count"] == 1
    assert notices["body_max_chars"] == 700 - notices["chars"]
    assert notices["body_rendered_chars"] + notices["chars"] == len(prompt)
    assert sampler.last_metadata["max_chars"] == 700
    assert sampler.last_metadata["rendered_chars"] == len(prompt)
    assert validate_prompt_section_budget_report(
        sampler.last_metadata["section_budget"]
    )["ok"]


def test_protected_notice_survives_when_required_sections_overflow():
    sampler = PromptSampler(
        max_prompt_chars=400,
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    prompt = sampler.build(
        _parent(),
        [],
        _problem(task="T" * 2000),
        extra_context="",
        template=_TEMPLATE,
    )

    assert len(prompt) == 400
    assert sampler.last_metadata["truncated"] is True
    assert prompt.endswith(IMMUTABLE_EVALUATOR_NOTICE + "\n")


def test_protected_notice_reserves_provider_tokens():
    sampler = PromptSampler(
        max_prompt_estimated_tokens=400,
        prompt_token_counter=_word_counter,
        prompt_token_counter_name="fixture-wordpiece",
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    prompt = sampler.build(
        _parent(),
        [],
        _problem(context=" ".join(f"ctx{i}" for i in range(300))),
        extra_context=" ".join(f"extra{i}" for i in range(300)),
        template=_TEMPLATE,
    )

    assert _word_counter(prompt) <= 400
    assert IMMUTABLE_EVALUATOR_NOTICE in prompt
    notices = sampler.last_metadata["protected_notices"]
    assert notices["body_max_estimated_tokens"] == 400 - _word_counter(
        f"\n{PROTECTED_PROMPT_NOTICES_HEADER}\n{IMMUTABLE_EVALUATOR_NOTICE}\n"
    )


def test_budget_that_cannot_fit_protected_notices_fails_instead_of_cutting():
    sampler = PromptSampler(
        max_prompt_chars=50,
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    with pytest.raises(PromptTemplateError, match="cannot fit protected notices"):
        sampler.build(_parent(), [], _problem(), extra_context="", template=_TEMPLATE)


def test_protected_notices_without_budget_are_appended_verbatim():
    plain = PromptSampler()
    noticed = PromptSampler(protected_notices=["Notice A", "Notice B"])
    kwargs = dict(extra_context="x", template=_TEMPLATE)

    base = plain.build(_parent(), [], _problem(), **kwargs)
    with_notices = noticed.build(_parent(), [], _problem(), **kwargs)

    assert with_notices == base + f"\n{PROTECTED_PROMPT_NOTICES_HEADER}\nNotice A\nNotice B\n"
    assert "protected_notices" not in plain.last_metadata


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("one notice", "list or tuple"),
        ([""], "non-empty"),
        ([3], "non-empty"),
        (["same", "same"], "duplicate"),
        ([f"token {FAKE_SECRET}"], "secret-like"),
        (["bad​notice"], "control characters"),
        (["x" * 2001], "exceeds"),
        ([f"n{i}" for i in range(9)], "at most"),
    ],
)
def test_protected_notices_validation(value, message):
    with pytest.raises(PromptTemplateError, match=message):
        validate_prompt_protected_notices(value)


# -- held-out guard under budgets ---------------------------------------------


def test_holdout_guard_still_runs_after_budget_packing():
    sampler = PromptSampler(
        max_prompt_chars=600,
        holdout_guard=HoldoutLeakGuard.from_partition(None, [HOLDOUT_LABEL]),
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    with pytest.raises(PromptLeakError):
        sampler.build(
            _parent(),
            [],
            _problem(task=f"Improve solve() for {HOLDOUT_LABEL}.", context="C" * 2000),
            extra_context="E" * 2000,
            template=_TEMPLATE,
        )
    assert sampler.last_metadata == {}


def test_holdout_guard_reports_on_budgeted_prompt_with_notice():
    sampler = PromptSampler(
        max_prompt_chars=600,
        holdout_guard=HoldoutLeakGuard.from_partition(None, [HOLDOUT_LABEL]),
        protected_notices=(IMMUTABLE_EVALUATOR_NOTICE,),
    )

    sampler.build(
        _parent(),
        [],
        _problem(context="C" * 2000),
        extra_context="E" * 2000,
        template=_TEMPLATE,
    )

    assert sampler.last_metadata["prompt_guard"]["action"] == "allowed"


# -- failure memory -----------------------------------------------------------


def _failure_record(error: str, generation: int = 1) -> dict:
    return {
        "program_id": f"p{generation}",
        "generation": generation,
        "error": error,
        "diff_error": None,
        "changed_files": ["main.py"],
        "mutation_text": "",
        "is_valid": False,
        "evaluation": {"error": error, "stderr": "", "stages": []},
    }


def test_failure_memory_section_is_redacted_bounded_and_reported():
    memory = FailureMemory()
    for generation in range(1, 8):
        memory.add_record(
            _failure_record(
                f"RuntimeError{generation}: api_key={FAKE_SECRET} " + "z" * 900,
                generation,
            )
        )
    sampler = PromptSampler(rng=random.Random(0))

    prompt = sampler.build(
        _parent(),
        [],
        _problem(),
        extra_context="",
        failure_memory=memory,
        failure_memory_top_k=3,
    )

    assert FAKE_SECRET not in prompt
    assert "[KNOWN FAILURE PATTERNS - avoid repeating these]" in prompt
    retrieval = sampler.last_metadata["failure_memory_retrieval"]
    assert retrieval["retrieved_count"] <= 3
    assert retrieval["render_redacted"] is False
    assert 0 < retrieval["rendered_chars"] <= 3 * 1000
    assert FAKE_SECRET not in repr(sampler.last_metadata)


def test_failure_memory_render_pass_redacts_reintroduced_secret(monkeypatch):
    memory = FailureMemory()
    memory.add_record(_failure_record("RuntimeError: boom"))

    def leaky_render(_reminders):
        return f"\n[KNOWN FAILURE PATTERNS - avoid repeating these]\n- api_key={FAKE_SECRET}\n"

    monkeypatch.setattr(
        failure_memory_module, "render_failure_memory_reminders", leaky_render
    )
    sampler = PromptSampler()

    prompt = sampler.build(
        _parent(), [], _problem(), extra_context="", failure_memory=memory
    )

    assert FAKE_SECRET not in prompt
    assert sampler.last_metadata["failure_memory_retrieval"]["render_redacted"] is True


def test_failure_memory_is_first_dropped_under_budget():
    memory = FailureMemory()
    memory.add_record(_failure_record("RuntimeError: " + "y" * 900))
    sampler = PromptSampler(max_prompt_chars=1400)
    template = "{task}\n{recent_failures}\n{context}\n{mutation_instructions}"

    prompt = sampler.build(
        _parent(),
        [],
        _problem(context="keep this context"),
        extra_context="",
        template=template,
        failure_memory=memory,
    )

    decisions = sampler.last_metadata["section_budget"]["packing"]["decisions"]
    assert [d["name"] for d in decisions] == ["recent_failures"]
    assert "keep this context" in prompt
    assert "[KNOWN FAILURE PATTERNS" not in prompt
