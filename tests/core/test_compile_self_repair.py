"""Offline tests for the bounded compile/syntax self-repair micro-turn (#364).

Every LLM is a scripted fake; no network or provider call is made.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field

import pytest

from libreevolve.core.budget import RunBudget
from libreevolve.core.self_repair import (
    MAX_REPAIR_ATTEMPTS_LIMIT,
    REDACTED_PATH,
    REPAIR_ROLE,
    SELF_REPAIR_SCHEMA,
    CompileResult,
    RepairError,
    RepairLLMReply,
    RepairRoleBudget,
    RepairUsage,
    SelfRepairConfig,
    SubprocessCompileRunner,
    build_repair_prompt,
    classify_compile_failure,
    classify_diff_apply_failure,
    classify_python_syntax,
    extract_repaired_source,
    make_compile_validator,
    make_python_syntax_validator,
    run_budget_guard,
    run_self_repair,
    sanitize_error_text,
)

PARENT = "def solve(xs):\n    return sorted(xs)\n"
BROKEN_CHILD = "def solve(xs)\n    return sorted(xs, reverse=True)\n"
STILL_BROKEN = "def solve(xs):\n    return sorted(xs, reverse=True\n"
FIXED = "def solve(xs):\n    return sorted(xs, reverse=True)\n"


@dataclass
class ScriptedLLM:
    """Returns pre-written replies in order and records every call."""

    replies: Sequence[RepairLLMReply | str]
    calls: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, prompt: str, role: str) -> RepairLLMReply | str:
        self.calls.append((prompt, role))
        if len(self.calls) > len(self.replies):
            raise AssertionError("unexpected extra repair call")
        return self.replies[len(self.calls) - 1]


def _fenced(code: str, lang: str = "python") -> str:
    return f"Here is the fix.\n```{lang}\n{code}```\n"


def _syntax_error(code: str = BROKEN_CHILD) -> RepairError:
    error = classify_python_syntax(code)
    assert error is not None
    return error


def _budget(**limits: object) -> RunBudget:
    values: dict[str, object] = {
        "max_generations": 10,
        "max_evaluations": None,
        "max_evaluator_seconds": None,
        "max_runtime_seconds": None,
        "started_at": 0.0,
        "started_at_utc": "2026-12-25T00:00:00Z",
    }
    values.update(limits)
    return RunBudget(**values)  # type: ignore[arg-type]


# -- repair loop -------------------------------------------------------------


def test_syntax_error_repaired_and_accepted_on_turn_two() -> None:
    llm = ScriptedLLM(
        [
            RepairLLMReply(_fenced(STILL_BROKEN), tokens=40, cost_microusd=7, seconds=0.5),
            RepairLLMReply(_fenced(FIXED), tokens=30, cost_microusd=5, seconds=0.25),
        ]
    )
    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=_syntax_error(),
        call_llm=llm,
        validator=make_python_syntax_validator(),
    )
    assert outcome.status == "repaired"
    assert outcome.repaired
    assert outcome.repaired_code == FIXED
    assert outcome.final_error is None
    assert [a.status for a in outcome.attempts] == ["failed", "repaired"]
    assert outcome.attempts[0].error is not None
    assert outcome.attempts[0].error.kind == "syntax"
    # Every call is tagged with the repair role, and usage is attributed to it.
    assert [role for _, role in llm.calls] == [REPAIR_ROLE, REPAIR_ROLE]
    assert outcome.usage == RepairUsage(
        calls=2, provider_attempts=2, tokens=70, cost_microusd=12, seconds=0.75
    )
    record = outcome.to_record()
    assert record["schema"] == SELF_REPAIR_SCHEMA
    assert record["role"] == "repair"
    assert record["usage"]["role"] == "repair"
    assert record["attempts_used"] == 2
    # Turn 2 sees the turn-1 child and its new error, not the original child.
    second_prompt = llm.calls[1][0]
    assert "attempt 2 of 2" in second_prompt
    assert STILL_BROKEN.rstrip("\n") in second_prompt
    assert PARENT.rstrip("\n") in second_prompt


def test_max_attempts_exhausted_returns_last_error() -> None:
    llm = ScriptedLLM([_fenced(STILL_BROKEN), _fenced("def solve(:\n    pass\n")])
    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=_syntax_error(),
        call_llm=llm,
        validator=make_python_syntax_validator(),
    )
    assert outcome.status == "exhausted"
    assert outcome.repaired_code is None
    assert len(llm.calls) == 2
    assert outcome.final_error is not None
    assert outcome.final_error == outcome.attempts[-1].error
    assert outcome.stop_reason == "max_repair_attempts_exhausted"
    # str replies have unknown cost, which stays unknown in the total.
    assert outcome.usage.cost_microusd is None
    assert outcome.to_record()["usage"]["cost_known"] is False


def test_zero_attempts_makes_no_calls() -> None:
    def never(prompt: str, role: str) -> str:
        raise AssertionError("K=0 must not call the LLM")

    def never_guard() -> str | None:
        raise AssertionError("K=0 must not consult the budget")

    error = _syntax_error()
    outcome = run_self_repair(
        config=SelfRepairConfig(),
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=error,
        call_llm=never,
        validator=make_python_syntax_validator(),
        budget_guard=never_guard,
    )
    assert SelfRepairConfig().max_repair_attempts == 0
    assert not SelfRepairConfig().enabled
    assert outcome.status == "disabled"
    assert outcome.attempts == ()
    assert outcome.final_error is error
    assert outcome.usage == RepairUsage()


def test_budget_guard_refuses_mid_loop() -> None:
    answers = iter([None, "llm_token_budget_exhausted"])
    guard_calls: list[int] = []

    def guard() -> str | None:
        guard_calls.append(1)
        return next(answers)

    llm = ScriptedLLM([_fenced(STILL_BROKEN)])
    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=_syntax_error(),
        call_llm=llm,
        validator=make_python_syntax_validator(),
        budget_guard=guard,
    )
    assert outcome.status == "budget_refused"
    assert outcome.stop_reason == "llm_token_budget_exhausted"
    assert len(llm.calls) == 1
    assert len(guard_calls) == 2
    assert len(outcome.attempts) == 1
    assert outcome.final_error == outcome.attempts[0].error


def test_run_budget_role_limit_refuses_repair_calls() -> None:
    budget = _budget(llm_role_token_limits={REPAIR_ROLE: 50})
    guard = run_budget_guard(budget)
    assert guard() is None

    def call(prompt: str, role: str) -> RepairLLMReply:
        reply = RepairLLMReply(_fenced(STILL_BROKEN), tokens=60, cost_microusd=1)
        budget.record_llm_call()
        budget.record_llm_tokens(reply.tokens, role=role)
        return reply

    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=_syntax_error(),
        call_llm=call,
        validator=make_python_syntax_validator(),
        budget_guard=guard,
    )
    assert outcome.status == "budget_refused"
    assert outcome.stop_reason is not None
    assert len(outcome.attempts) == 1
    assert budget.llm_tokens_by_role == {REPAIR_ROLE: 60}
    assert "mutation" not in budget.llm_tokens_by_role


def test_repair_role_budget_counts_prior_spend() -> None:
    config = SelfRepairConfig(
        max_repair_attempts=2, repair_role_budget=RepairRoleBudget(max_tokens=100)
    )
    llm = ScriptedLLM([RepairLLMReply(_fenced(STILL_BROKEN), tokens=30, cost_microusd=0)])
    outcome = run_self_repair(
        config=config,
        parent_code=PARENT,
        failed_child=BROKEN_CHILD,
        error=_syntax_error(),
        call_llm=llm,
        validator=make_python_syntax_validator(),
        spent_before=RepairUsage(calls=3, tokens=80, cost_microusd=0),
    )
    assert outcome.status == "budget_refused"
    assert outcome.stop_reason == "repair_role_tokens_exhausted"
    assert len(llm.calls) == 1


def test_repair_role_budget_refuses_unknown_cost_under_cost_cap() -> None:
    budget = RepairRoleBudget(max_cost_microusd=1_000)
    assert budget.refusal(RepairUsage()) is None
    assert budget.refusal(RepairUsage(calls=1, cost_microusd=None)) == "repair_role_cost_unknown"
    assert budget.run_budget_role_limits() == {
        "llm_role_cost_microusd_limits": {REPAIR_ROLE: 1_000}
    }


def test_llm_exceptions_propagate_unchanged() -> None:
    class Cancelled(BaseException):
        pass

    def cancel(prompt: str, role: str) -> str:
        raise Cancelled()

    with pytest.raises(Cancelled):
        run_self_repair(
            config=SelfRepairConfig(max_repair_attempts=1),
            parent_code=PARENT,
            failed_child=BROKEN_CHILD,
            error=_syntax_error(),
            call_llm=cancel,
            validator=make_python_syntax_validator(),
        )


# -- diff-apply failures ---------------------------------------------------------


def test_diff_apply_failure_is_classified_and_repaired() -> None:
    bad_edit = "<<<<<<< SEARCH\n    return sorted(ys)\n=======\n    return []\n>>>>>>> REPLACE"
    error = classify_diff_apply_failure("search_not_found")
    assert error.kind == "diff_apply"
    assert error.code == "search_not_found"
    assert "verbatim" in error.message

    good_edit = (
        "<<<<<<< SEARCH\n    return sorted(xs)\n=======\n"
        "    return sorted(xs, reverse=True)\n>>>>>>> REPLACE"
    )
    llm = ScriptedLLM([bad_edit, good_edit])
    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=PARENT,
        failed_child=PARENT,
        failed_edit=bad_edit,
        error=error,
        call_llm=llm,
        validator=make_python_syntax_validator(mode="diff"),
        mode="diff",
    )
    assert outcome.status == "repaired"
    assert outcome.repaired_code == FIXED
    first_prompt, second_prompt = (prompt for prompt, _ in llm.calls)
    assert "Proposed edit that failed to apply" in first_prompt
    assert "sorted(ys)" in first_prompt
    assert "SEARCH/REPLACE" in first_prompt
    # The failed reply is shown as the failed edit of turn 2.
    assert outcome.attempts[0].error is not None
    assert outcome.attempts[0].error.kind == "diff_apply"
    assert "sorted(ys)" in second_prompt


def test_skeleton_violation_hint() -> None:
    error = classify_diff_apply_failure("skeleton_violation:outside_editable_region")
    assert "EVOLVE-BLOCK" in error.summary


# -- compile failures ---------------------------------------------------------------

C_BROKEN = "int main(void) {\n    return 0\n}\n"
C_FIXED = "int main(void) {\n    return 0;\n}\n"
GCC_STDERR = (
    "candidate.c: In function 'main':\n"
    "candidate.c:2:13: error: expected ';' before '}' token\n"
    "    2 |     return 0\n      |             ^\n"
)


class FakeCompiler:
    """Fails unless the source has a semicolon after ``return 0``."""

    def __init__(self) -> None:
        self.sources: list[str] = []

    def __call__(self, source: str) -> CompileResult:
        self.sources.append(source)
        if "return 0;" in source:
            return CompileResult(0)
        return CompileResult(1, stderr=GCC_STDERR)


def test_c_compile_error_with_fake_runner_is_repaired() -> None:
    error = classify_compile_failure("c", returncode=1, stderr=GCC_STDERR)
    assert error is not None
    assert error.kind == "compile"
    assert error.language == "c"
    assert (error.file, error.line, error.column) == ("candidate.c", 2, 13)
    assert error.summary == "expected ';' before '}' token"
    assert "return 0" in error.message  # the exact compiler text is kept

    compiler = FakeCompiler()
    llm = ScriptedLLM([_fenced(C_BROKEN, "c"), _fenced(C_FIXED, "c")])
    outcome = run_self_repair(
        config=SelfRepairConfig(max_repair_attempts=2),
        parent_code=C_FIXED.replace("0;", "1;"),
        failed_child=C_BROKEN,
        error=error,
        call_llm=llm,
        validator=make_compile_validator(compiler, language="c"),
    )
    assert outcome.status == "repaired"
    assert outcome.repaired_code == C_FIXED
    assert compiler.sources == [C_BROKEN, C_FIXED]
    assert "```c" in llm.calls[0][0]


def test_rust_and_verilog_diagnostics_are_parsed() -> None:
    rust = classify_compile_failure(
        "rust",
        returncode=1,
        stderr=(
            "error[E0425]: cannot find value `y` in this scope\n"
            " --> src/main.rs:3:5\n  |\n3 |     y\n  |     ^ not found\n"
        ),
    )
    assert rust is not None
    assert (rust.code, rust.file, rust.line, rust.column) == ("E0425", "src/main.rs", 3, 5)
    verilator = classify_compile_failure(
        "verilog",
        returncode=1,
        stderr="%Error: top.v:4:7: syntax error, unexpected endmodule\n",
    )
    assert verilator is not None
    assert (verilator.code, verilator.file, verilator.line) == ("verilator_error", "top.v", 4)
    iverilog = classify_compile_failure(
        "verilog", returncode=2, stderr="top.v:9: syntax error\n"
    )
    assert iverilog is not None
    assert (iverilog.code, iverilog.line) == ("iverilog_error", 9)
    assert classify_compile_failure("c", returncode=0) is None
    timeout = classify_compile_failure("c", returncode=None, timed_out=True)
    assert timeout is not None and timeout.code == "compile_timeout"


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler on PATH")
def test_real_c_compiler_reports_and_accepts() -> None:
    runner = SubprocessCompileRunner(argv=("cc", "-fsyntax-only", "-x", "c"))
    failed = runner(C_BROKEN)
    assert failed.returncode not in (0, None)
    error = classify_compile_failure("c", returncode=failed.returncode, stderr=failed.stderr)
    assert error is not None
    assert error.kind == "compile"
    assert error.line == 2 or error.line == 3
    assert "le-repair-" not in error.message  # temp directory is not leaked
    assert runner(C_FIXED).returncode == 0


# -- redaction, truncation, line endings, determinism -------------------------------


def test_error_text_is_redacted_and_truncated() -> None:
    secret_line = "api_key=sk-proj-ABCDEFGHIJKLMNOPQRSTUV"  # pragma: allowlist secret
    held_out = "/srv/task/held_out/cases/case_7.json"
    workspace = "/tmp/le-run-123/workspace"
    stderr = (
        f"{workspace}/candidate.c:2:13: error: expected ';'\n"
        f"note: {secret_line}\n"
        f"note: reading {held_out}\n" + "x" * 10_000 + "\nlast line summary\n"
    )
    error = classify_compile_failure(
        "c", returncode=1, stderr=stderr, max_chars=500, redact_paths=[workspace]
    )
    assert error is not None
    assert "sk-proj" not in error.message
    assert "ABCDEFGHIJKLMNOPQRSTUV" not in error.message
    assert "held_out" not in error.message
    assert workspace not in error.message
    assert REDACTED_PATH in error.message
    assert len(error.message) <= 500
    assert "chars truncated" in error.message
    assert error.message.rstrip().endswith("last line summary")
    assert error.file == f"{REDACTED_PATH}/candidate.c"

    windows = sanitize_error_text(
        "C:\\runs\\ws\\candidate.c:1: error", redact_paths=["C:/runs/ws"]
    )
    assert windows.startswith(REDACTED_PATH)


def test_repair_prompt_never_contains_unsanitized_error() -> None:
    error = classify_compile_failure(
        "c", returncode=1, stderr="candidate.c:1:1: error: token=hunter2-secret-value\n"
    )
    assert error is not None
    prompt = build_repair_prompt(
        parent_code=C_FIXED, failed_child=C_BROKEN, error=error, attempt=1, max_attempts=1
    )
    assert "hunter2" not in prompt.text
    assert "[REDACTED]" in prompt.text


def test_crlf_input_is_normalized() -> None:
    crlf_child = BROKEN_CHILD.replace("\n", "\r\n")
    error = classify_python_syntax(crlf_child)
    assert error is not None
    assert error.line == 1
    assert "\r" not in error.message
    assert classify_python_syntax(FIXED.replace("\n", "\r\n")) is None

    crlf_stderr = GCC_STDERR.replace("\n", "\r\n")
    compiled = classify_compile_failure("c", returncode=1, stderr=crlf_stderr)
    assert compiled is not None
    assert (compiled.line, compiled.column) == (2, 13)
    assert "\r" not in compiled.message

    edit = (
        "<<<<<<< SEARCH\r\n    return sorted(xs)\r\n=======\r\n"
        "    return sorted(xs, reverse=True)\r\n>>>>>>> REPLACE"
    )
    validation = make_python_syntax_validator(mode="diff")(edit, PARENT.replace("\n", "\r\n"))
    assert validation.ok
    assert validation.candidate == FIXED
    prompt = build_repair_prompt(
        parent_code=PARENT.replace("\n", "\r\n"),
        failed_child=crlf_child,
        error=error,
        attempt=1,
        max_attempts=1,
    )
    assert "\r" not in prompt.text
    assert extract_repaired_source("```python\r\nx = 1\r\n```") == "x = 1\n"


def test_outcomes_and_prompts_are_deterministic() -> None:
    def run() -> dict:
        llm = ScriptedLLM(
            [
                RepairLLMReply(_fenced(STILL_BROKEN), tokens=4, cost_microusd=1, seconds=0.1),
                RepairLLMReply(_fenced(FIXED), tokens=5, cost_microusd=2, seconds=0.2),
            ]
        )
        return run_self_repair(
            config=SelfRepairConfig(max_repair_attempts=2),
            parent_code=PARENT,
            failed_child=BROKEN_CHILD,
            error=_syntax_error(),
            call_llm=llm,
            validator=make_python_syntax_validator(),
        ).to_record()

    first, second = run(), run()
    assert first == second
    assert first["attempts"][0]["prompt_sha256"] == second["attempts"][0]["prompt_sha256"]
    assert first["usage"]["seconds"] == pytest.approx(0.3)


# -- settings -------------------------------------------------------------------


def test_config_validation_and_mapping() -> None:
    assert MAX_REPAIR_ATTEMPTS_LIMIT == 2
    with pytest.raises(ValueError):
        SelfRepairConfig(max_repair_attempts=3)
    with pytest.raises(ValueError):
        SelfRepairConfig(max_repair_attempts=-1)
    with pytest.raises(TypeError):
        SelfRepairConfig(max_repair_attempts=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RepairRoleBudget(max_tokens=0)
    config = SelfRepairConfig.from_mapping(
        {"max_repair_attempts": 1, "repair_role_budget": {"max_tokens": 500, "max_calls": 4}}
    )
    assert config.enabled
    assert config.repair_role_budget == RepairRoleBudget(max_calls=4, max_tokens=500)
    assert config.to_record()["repair_role_budget"]["max_tokens"] == 500
    with pytest.raises(ValueError):
        SelfRepairConfig.from_mapping({"max_repair_attempt": 1})
    with pytest.raises(ValueError):
        SelfRepairConfig.from_mapping({"repair_role_budget": {"tokens": 1}})
    with pytest.raises(TypeError):
        run_budget_guard(object())
