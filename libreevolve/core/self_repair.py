"""Offline decision and retry logic for a failed mutation.

The caller supplies the model call, mutation application and static validation;
this module neither calls an evaluator nor manages run-wide accounting. Each
response is a complete mutation against the original parent, not a patch on a
previous failed response. Callback exceptions, including cancellation, propagate.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

from libreevolve.core.candidate import CandidateWorkspace, normalize_candidate_path
from libreevolve.core.consistency_check import ConsistencyReport

Failure = str | ConsistencyReport

# Only codes emitted by the diff engine for correctable response formatting or
# matching errors. Policy, novelty and evaluator failures are never admitted.
_EDIT_ERRORS = frozenset({
    "no_diff_blocks", "search_not_found", "ambiguous_search_match",
    "no_valid_changes", "fuzzy_match_bounds_exceeded", "fuzzy_reindent_unsafe",
})


@dataclass(frozen=True)
class RepairResult:
    """Successful workspace or last failure, and the number of calls made."""

    workspace: CandidateWorkspace | None
    failure: Failure | None
    attempts: int


def _diagnostic(failure: Failure) -> str | None:
    """Construct feedback from an allowlist; never forward arbitrary text or paths."""
    if isinstance(failure, str):
        if failure in _EDIT_ERRORS:
            return failure
        path, separator, code = failure.partition(":")
        if not separator or code not in _EDIT_ERRORS:
            return None
        try:
            # Workspace errors use normalized relative paths, including explicitly
            # allowed reserved paths. Never include that path in model feedback.
            normalized = normalize_candidate_path(path)
        except ValueError:
            try:
                normalized = normalize_candidate_path(path, allowed_reserved_paths=(path,))
            except ValueError:
                return None
        return code if normalized == path else None
    if not isinstance(failure, ConsistencyReport) or failure.status != "failed":
        return None
    errors = failure.errors
    if not errors or any(item.kind != "syntax_error" for item in errors):
        return None
    line = errors[0].line
    if type(line) is int and 0 < line <= 1_000_000_000:
        return f"syntax_error at line {line}"
    return "syntax_error"


def repair_mutation(
    parent: CandidateWorkspace,
    failure: Failure,
    *,
    max_attempts: int,
    remaining_allowance: int,
    call: Callable[[str], str],
    apply: Callable[[CandidateWorkspace, str], tuple[CandidateWorkspace, str | None]],
    validate: Callable[[CandidateWorkspace], ConsistencyReport | None],
) -> RepairResult:
    """Try at most two repair calls, bounded by the caller's remaining allowance.

    ``failure`` is an edit error code or a consistency report, never evaluator
    output. Validation returns a consistency report (or None on success); a
    skipped report is not success. The caller is responsible for reserving and
    accounting for its allowance and enforcing any other policy before invoking
    this helper. Feedback intentionally omits paths and free-form messages.
    """
    if type(max_attempts) is not int or not 0 <= max_attempts <= 2:
        raise ValueError("max_attempts must be an integer between 0 and 2")
    if type(remaining_allowance) is not int or remaining_allowance < 0:
        raise ValueError("remaining_allowance must be a nonnegative integer")

    diagnostic = _diagnostic(failure)
    if not diagnostic or not max_attempts or not remaining_allowance:
        return RepairResult(None, failure, 0)
    original = deepcopy(parent)
    attempts = 0
    for _ in range(min(max_attempts, remaining_allowance)):
        response = call(diagnostic)
        attempts += 1
        child, error = apply(deepcopy(original), response)
        if error is not None:
            failure = error
        else:
            report = validate(child)
            if report is None or report.status == "passed":
                return RepairResult(child, None, attempts)
            failure = report
        diagnostic = _diagnostic(failure)
        if diagnostic is None:
            break
    return RepairResult(None, failure, attempts)
