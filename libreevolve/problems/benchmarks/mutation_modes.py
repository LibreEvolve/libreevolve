"""Offline comparison of recorded mutation runs under a shared contract.

Inputs are observations supplied by the caller, not verified run artifacts. Fitness
values are training fitness on a common, higher-is-better scale. Each attempt
represents one proposal/LLM call; invalid evaluations and application failures
remain in the attempt denominator. No held-out scores or rankings are produced.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, fields
import math
from typing import Literal, Sequence

Arm = Literal["diff", "full", "adaptive"]
EditMode = Literal["diff", "full"]
Outcome = Literal["application_failure", "invalid", "valid"]
ARMS = ("diff", "full", "adaptive")


@dataclass(frozen=True)
class ComparisonContract:
    """Identities must cover the complete configuration, e.g. canonical hashes.

    Limits are maximum proposal calls and evaluation calls, respectively; the
    comparator checks limits and recorded usage, not actual resource consumption.
    """

    problem: str
    seed: int
    initial_program_id: str
    model_id: str
    model_settings_id: str
    evaluator_id: str
    evaluator_settings_id: str
    llm_call_limit: int
    evaluation_limit: int
    initial_training_fitness: float


@dataclass(frozen=True)
class MutationAttempt:
    """Selected concrete mode and outcome of one attempted proposal.

    Use ``selected_mode`` from the proposal's select_mutation_mode record.
    ``invalid`` means an evaluation was attempted but did not yield a valid result.
    """

    selected_mode: EditMode
    outcome: Outcome


@dataclass(frozen=True)
class MutationRun:
    contract: ComparisonContract
    arm: Arm
    attempts: tuple[MutationAttempt, ...]
    final_training_fitness: float


@dataclass(frozen=True)
class ArmSummary:
    arm: Arm
    attempted_edits: int
    application_failures: int
    valid_evaluations: int
    diff_attempts: int
    full_attempts: int
    application_failure_rate: float | None
    valid_evaluation_rate: float | None
    training_fitness_change: float
    change_vs_diff: float


@dataclass(frozen=True)
class GroupSummary:
    problem: str
    seed: int
    arms: tuple[ArmSummary, ...]


@dataclass(frozen=True)
class ComparisonReport:
    groups: tuple[GroupSummary, ...]

    def to_record(self) -> dict[str, object]:
        """Return a JSON-compatible report in stable problem, seed and arm order."""
        return {"schema": "libreevolve.mutation_mode_comparison.v1", **asdict(self)}


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _fitness(value: object) -> bool:
    return _finite(value) and (not isinstance(value, int) or float(value) == value)


def _validate(run: MutationRun) -> None:
    if not isinstance(run, MutationRun) or not isinstance(run.contract, ComparisonContract):
        raise ValueError("each run must have a comparison contract")
    c = run.contract
    for name in ("problem", "initial_program_id", "model_id", "model_settings_id",
                 "evaluator_id", "evaluator_settings_id"):
        value = getattr(c, name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty identity")
    for name in ("seed", "llm_call_limit", "evaluation_limit"):
        value = getattr(c, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if not _fitness(c.initial_training_fitness) or not _fitness(run.final_training_fitness):
        raise ValueError("training fitness must be finite and integer scores exactly representable as floats")
    if not _finite(run.final_training_fitness - c.initial_training_fitness):
        raise ValueError("training fitness change must be finite")
    if run.arm not in ARMS:
        raise ValueError("unknown configured arm")
    if not isinstance(run.attempts, tuple):
        raise ValueError("attempts must be a tuple")
    evaluated = 0
    for attempt in run.attempts:
        if not isinstance(attempt, MutationAttempt):
            raise ValueError("invalid attempt")
        if attempt.selected_mode not in ("diff", "full") or (
            run.arm != "adaptive" and run.arm != attempt.selected_mode
        ):
            raise ValueError("selected mode is inconsistent with configured arm")
        if attempt.outcome not in ("application_failure", "invalid", "valid"):
            raise ValueError("unknown attempt outcome")
        evaluated += attempt.outcome != "application_failure"
    if len(run.attempts) > c.llm_call_limit or evaluated > c.evaluation_limit:
        raise ValueError("recorded usage exceeds compute limits")


def compare_mutation_runs(runs: Sequence[MutationRun]) -> ComparisonReport:
    """Compare exactly one run per arm for each problem and seed.

    Contract equality is required within each group. Changes are final minus
    initial training fitness; paired differences subtract the diff arm's final fitness.
    Integer fitness values must be exactly representable as finite floats.
    A group may use less than its limits; usage is shown through attempt counts.
    Raises ValueError for incomplete, inconsistent or over-budget observations.
    """
    groups: dict[tuple[str, int], dict[str, MutationRun]] = defaultdict(dict)
    for run in runs:
        _validate(run)
        key = (run.contract.problem, run.contract.seed)
        if run.arm in groups[key]:
            raise ValueError(f"duplicate arm {run.arm} for {key!r}")
        groups[key][run.arm] = run
    if not groups:
        raise ValueError("at least one group is required")
    result: list[GroupSummary] = []
    for (problem, seed), by_arm in sorted(groups.items()):
        if set(by_arm) != set(ARMS):
            raise ValueError(f"missing arms for {(problem, seed)!r}")
        baseline = by_arm["diff"].contract
        for arm in ARMS:
            contract = by_arm[arm].contract
            for field in fields(ComparisonContract):
                if getattr(contract, field.name) != getattr(baseline, field.name):
                    raise ValueError(f"{field.name} differs for {(problem, seed)!r}")
        diff_final = by_arm["diff"].final_training_fitness
        summaries: list[ArmSummary] = []
        for arm in ARMS:
            run = by_arm[arm]
            total = len(run.attempts)
            failed = sum(a.outcome == "application_failure" for a in run.attempts)
            valid = sum(a.outcome == "valid" for a in run.attempts)
            change = run.final_training_fitness - baseline.initial_training_fitness
            paired = run.final_training_fitness - diff_final
            if not _finite(paired):
                raise ValueError("paired fitness change must be finite")
            summaries.append(ArmSummary(
                arm=run.arm, attempted_edits=total, application_failures=failed,
                valid_evaluations=valid,
                diff_attempts=sum(a.selected_mode == "diff" for a in run.attempts),
                full_attempts=sum(a.selected_mode == "full" for a in run.attempts),
                application_failure_rate=failed / total if total else None,
                valid_evaluation_rate=valid / total if total else None,
                training_fitness_change=change, change_vs_diff=paired,
            ))
        result.append(GroupSummary(problem, seed, tuple(summaries)))
    return ComparisonReport(tuple(result))


def _budget_report_record(runs: Sequence[MutationRun]) -> dict[str, object]:
    """Serialize shared contracts and per-arm call usage for validated runs.

    Proposal calls count all attempts. Evaluation calls count every outcome
    except application failures. The comparison function owns validation and
    stable group ordering, so this view cannot report mismatched contracts.
    """
    report = compare_mutation_runs(runs)
    by_group: dict[tuple[str, int], dict[str, MutationRun]] = defaultdict(dict)
    for run in runs:
        by_group[(run.contract.problem, run.contract.seed)][run.arm] = run

    groups: list[dict[str, object]] = []
    for summary in report.groups:
        group_runs = by_group[(summary.problem, summary.seed)]
        shared_contract = group_runs["diff"].contract
        arm_records: list[dict[str, object]] = []
        for arm_summary in summary.arms:
            run = group_runs[arm_summary.arm]
            evaluations = sum(
                attempt.outcome != "application_failure" for attempt in run.attempts
            )
            arm_records.append({
                "arm": run.arm,
                "consumed_proposal_calls": len(run.attempts),
                "remaining_proposal_calls": shared_contract.llm_call_limit - len(run.attempts),
                "consumed_evaluation_calls": evaluations,
                "remaining_evaluation_calls": shared_contract.evaluation_limit - evaluations,
            })
        groups.append({"contract": asdict(shared_contract), "arms": arm_records})
    return {"schema": "libreevolve.mutation_mode_budget_report.v1", "groups": groups}
