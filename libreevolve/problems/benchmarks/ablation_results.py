"""Versioned ablation results built from equal-budget runner receipts.

:func:`build_ablation_results` turns one or more saved
``ablation_runner_report_v1`` reports (one per benchmark target) into a
``libreevolve.ablation_results.v1`` record: per-run receipts, best-so-far
scores at fixed fractions of the shared evaluation budget, per-variant curve
summaries, the runner's paired comparisons (equal provider spend under equal
caps, with excluded seeds and their typed reasons), documented gaps and
Figure 8 panel coverage.

Comparisons affected by a receipt rejected here are omitted, since the
runner's saved statistics still include that receipt. A derived seed baseline
also makes all seed comparisons dependent on every completed receipt.
Both build and validation recompute comparisons from retained scores and
provider spend. New records save the seed score and subprocess counts.
For original v1 files, validation requires a common seed score reproducing
all saved seed comparisons and consistent per-run counts. A bounded search
that finds no such score leaves the comparisons unsupported.

This is a new record family. It does not change any of the frozen cross-tier
contracts in ``docs/adr/alphaevolve_data_contracts.md``; it only reads runner
reports.

Evidence labels are carried, never invented. ``genuine_model_run`` and
``live_model_verified`` are recomputed from each source's runs with the
runner's rules and may only be lowered (every lowering is listed). One record
never mixes offline-fixture sources with other sources. Typed invalid
receipts stay in ``runs`` with their ``invalid_reason`` and never contribute
scores. Nothing here claims parity with, or reproduction of, the paper.
"""
from __future__ import annotations

import copy
import json
import math
import re
import struct
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from libreevolve.problems.benchmarks.ablation_registry import (
    AblationRegistry,
    AblationRegistryError,
    load_registry,
    recompute_runner_evidence,
    run_is_genuine,
)
from libreevolve.tools import ablation_runner as _runner

RESULTS_SCHEMA = "libreevolve.ablation_results.v1"
BUDGET_AXIS = "fraction_of_max_evaluations"
BUDGET_UNIT = "evaluations"
BUDGET_FRACTIONS: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0)
HONESTY_NOTE = (
    "Equal-budget ablation results of this implementation only, built from runner "
    "receipts. They do not reproduce or claim parity with the AlphaEvolve paper; gap "
    "variants were not run; offline-fixture results say nothing about real models."
)

# Typed reasons a run receipt is not scored (added to the runner's own reasons).
REASON_RECEIPT_OVER_BUDGET = "receipt_over_budget"
REASON_RECEIPT_INVALID_COUNT = "receipt_invalid_count"
REASON_RECEIPT_CURVE = "receipt_curve_inconsistent"
REASON_RECEIPT_UNEXPECTED = "receipt_unexpected_arm_or_seed"

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_FAMILY_RE = re.compile(r"[a-z][a-z0-9_]{1,79}")
_ABS_TOL = 1e-9
_MAX_BASELINE_TRIALS = 4096
_SUBPROCESS_ATTEMPTS = "evaluator_subprocess_attempts_used"


class AblationResultsError(ValueError):
    """A source report or target declaration cannot be turned into results."""


@dataclass(frozen=True)
class ResultSource:
    """One saved runner report and the benchmark target it covers."""

    target_id: str
    target_family: str
    runner_report: Mapping[str, Any]
    description: str = ""


@dataclass(frozen=True)
class ResultsIssue:
    code: str
    message: str

    def to_json(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class ResultsValidation:
    ok: bool
    record_count: int
    issues: tuple[ResultsIssue, ...]


# --------------------------------------------------------------------------
# Building


def build_ablation_results(sources: Sequence[ResultSource], *,
                           registry: AblationRegistry | None = None) -> dict[str, Any]:
    """Build a results record from runner reports, one per target."""
    registry = registry or load_registry()
    if not sources:
        raise AblationResultsError("at least one source report is required")
    target_ids = [s.target_id for s in sources]
    if any(not isinstance(target_id, str) for target_id in target_ids):
        raise AblationResultsError("target_id must be a string")
    if len(set(target_ids)) != len(target_ids):
        raise AblationResultsError("each target may appear in only one source")
    built = [_build_source(source, registry) for source in sources]
    offline_flags = {b["source"]["offline_fixture"] for b in built}
    if len(offline_flags) != 1:
        raise AblationResultsError("one results record may not mix offline fixtures with other sources")
    offline = offline_flags.pop()
    live = (not offline) and all(b["source"]["live_model_verified"] for b in built)
    genuine = any(b["source"]["genuine_model_run"] for b in built)
    if offline:
        label = _runner.EVIDENCE_OFFLINE_FIXTURE
    elif genuine:
        label = _runner.EVIDENCE_LIVE_RESPONSES
    else:
        label = _runner.EVIDENCE_NO_RESPONSE
    runs = [r for b in built for r in b["runs"]]
    records = [r for b in built for r in b["records"]]
    targets = [b["target"] for b in built]
    record: dict[str, Any] = {
        "schema": RESULTS_SCHEMA,
        "registry_sha256": registry.sha256,
        "budget_axis": BUDGET_AXIS,
        "budget_unit": BUDGET_UNIT,
        "budget_fractions": list(BUDGET_FRACTIONS),
        "evidence": {
            "evidence_label": label,
            "offline_fixture": offline,
            "genuine_model_run": genuine,
            "live_model_verified": live,
        },
        "targets": targets,
        "sources": [b["source"] for b in built],
        "runs": runs,
        "records": records,
        "curve_summaries": curve_summaries(records),
        "comparisons": {b["target"]["target_id"]: b["comparisons"] for b in built},
        "pairing_rule": _runner.PAIRING_RULE,
        "gaps": [g for b in built for g in b["gaps"]],
        "figure8_coverage": figure8_coverage(registry, targets, runs),
        "honesty_note": HONESTY_NOTE,
        "source_parity_verified": False,
    }
    record["figure8_complete"] = bool(record["figure8_coverage"]) and all(
        not panel["missing"] for panel in record["figure8_coverage"].values())
    return record


def _build_source(source: ResultSource, registry: AblationRegistry) -> dict[str, Any]:
    report = source.runner_report
    if not isinstance(source.target_id, str) or _ID_RE.fullmatch(source.target_id) is None:
        raise AblationResultsError(f"invalid target_id {source.target_id!r}")
    if not isinstance(source.target_family, str) or _FAMILY_RE.fullmatch(source.target_family) is None:
        raise AblationResultsError(f"invalid target_family {source.target_family!r}")
    if not isinstance(report, Mapping) or report.get("kind") != _runner.REPORT_KIND:
        raise AblationResultsError(f"source for {source.target_id} is not a {_runner.REPORT_KIND}")
    budget = report.get("budget_verification")
    if not isinstance(budget, Mapping):
        raise AblationResultsError(f"source for {source.target_id} has no budget_verification")
    max_calls, max_evals, seeds = (budget.get("max_llm_calls"), budget.get("max_evaluations"),
                                   budget.get("seeds"))
    if type(max_calls) is not int or type(max_evals) is not int or max_calls < 1 or max_evals < 1 \
            or not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds) \
            or len(seeds) != len(set(seeds)):
        raise AblationResultsError(f"source for {source.target_id} has malformed budget_verification")
    raw_runs = report.get("runs")
    if not isinstance(raw_runs, list):
        raise AblationResultsError(f"source for {source.target_id} has no runs list")
    arms = report.get("arms") if isinstance(report.get("arms"), Mapping) else {}
    executed = {name for name, arm in arms.items() if isinstance(arm, Mapping) and arm.get("executed")}
    duplicate_identities: set[tuple[str, str, int]] = set()
    identity_counts: dict[tuple[str, str, int], int] = {}
    for raw in raw_runs:
        if not isinstance(raw, Mapping) or raw.get("status") != _runner.STATUS_COMPLETED:
            continue
        arm, seed = raw.get("arm"), raw.get("seed")
        try:
            variant_id = registry.variant_for_arm(arm).variant_id if isinstance(arm, str) else None
        except AblationRegistryError:
            variant_id = None
        if variant_id is not None and arm in executed and type(seed) is int and seed in seeds:
            key = (variant_id, source.target_id, seed)
            identity_counts[key] = identity_counts.get(key, 0) + 1
    duplicate_identities = {key for key, count in identity_counts.items() if count > 1}
    runs: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    scored: dict[str, dict[int, _runner.RunRecord]] = {}
    rejected_arms: set[str] = set()
    rejected_completed = False
    for raw in raw_runs:
        if not isinstance(raw, Mapping):
            raise AblationResultsError(f"source for {source.target_id} has a non-object run")
        run = _run_receipt(raw, source.target_id, registry, executed, set(seeds), max_calls, max_evals,
                           duplicate_identities)
        runs.append(run)
        if raw.get("status") == _runner.STATUS_COMPLETED and run["status"] != _runner.STATUS_COMPLETED:
            rejected_completed = True
            if isinstance(raw.get("arm"), str):
                rejected_arms.add(raw["arm"])
        if run["status"] == _runner.STATUS_COMPLETED:
            if run["best_public_score"] is not None:
                _index_score(scored, run)
            records.extend(_fraction_records(run, raw.get("best_so_far"), max_evals))
    original_evidence = recompute_runner_evidence(report)
    evidence = recompute_runner_evidence({
        **report, "runs": [{**raw, "status": run["status"]} for raw, run in zip(raw_runs, runs)],
    })
    evidence["live_model_verified"] = (report.get("live_model_verified") is True
                                       and original_evidence["live_model_verified"]
                                       and evidence["live_model_verified"])
    evidence["downgrades"] = list(dict.fromkeys(original_evidence["downgrades"] + evidence["downgrades"]))
    gaps = []
    for gap in report.get("gaps", []) if isinstance(report.get("gaps"), list) else []:
        if isinstance(gap, Mapping) and isinstance(gap.get("name"), str):
            variant = _variant_for_arm(registry, gap["name"])
            gaps.append({"variant_id": variant.variant_id, "runner_arm": gap["name"],
                         "target_id": source.target_id,
                         "reason": str(gap.get("gap_reason") or "not run")})
    seed_score = report.get("seed_public_score")
    if not _finite(seed_score) or (rejected_completed and report.get("seed_public_score_source") != "supplied"):
        seed_score = None
    comparisons = {}
    raw_comparisons = report.get("comparisons") if isinstance(report.get("comparisons"), Mapping) else {}
    for key, table in raw_comparisons.items():
        if not isinstance(table, Mapping):
            continue
        baseline_arm = key[3:] if key.startswith("vs_") else key
        baseline = baseline_arm if baseline_arm == "seed" else _variant_for_arm(registry, baseline_arm).variant_id
        if baseline_arm in rejected_arms:
            continue
        retained = {}
        for arm, summary in sorted(table.items()):
            if arm in rejected_arms:
                continue
            variant_id = _variant_for_arm(registry, arm).variant_id
            if _comparison_supported(summary, variant_id, baseline, scored, seeds, seed_score):
                retained[variant_id] = _runner._json_safe(summary)
        if retained:
            comparisons[f"vs_{baseline}"] = retained
    return {
        "target": {
            "target_id": source.target_id,
            "target_family": source.target_family,
            "description": source.description,
        },
        "source": {
            "target_id": source.target_id,
            "runner_report_kind": _runner.REPORT_KIND,
            "runner_report_sha256": _runner._sha256_json(report),
            "spec_sha256": report.get("spec_sha256") if isinstance(report.get("spec_sha256"), str) else None,
            "max_llm_calls": max_calls,
            "max_evaluations": max_evals,
            "seeds": list(seeds),
            "seed_public_score": seed_score,
            "shared_budget_sha256": budget.get("shared_budget_sha256"),
            "evaluator_identity_sha256": budget.get("evaluator_identity_sha256"),
            "evidence_label": evidence["evidence_label"],
            "offline_fixture": evidence["offline_fixture"],
            "genuine_model_run": evidence["genuine_model_run"],
            "live_model_verified": evidence["live_model_verified"],
            "label_downgrades": evidence["downgrades"],
        },
        "runs": runs,
        "records": records,
        "gaps": gaps,
        "comparisons": comparisons,
    }


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _valid_counts(usage: object, fields: Sequence[str]) -> bool:
    return isinstance(usage, Mapping) and all(_is_count(usage.get(name)) for name in fields)


def _index_score(scored: dict[str, dict[int, _runner.RunRecord]], run: Mapping[str, Any]) -> None:
    """Restore the fields used by the runner's pairing and evaluation accounting."""
    usage = {field: run.get(field) for field in (*_runner._SPEND_FIELDS, *_runner._EVALUATION_FIELDS)}
    scored.setdefault(run["variant_id"], {})[run["seed"]] = _runner.RunRecord(
        arm=run["variant_id"], seed=run["seed"], status=_runner.STATUS_COMPLETED,
        provider_models=[], best_public_score=run["best_public_score"], **usage)


def _gains_at_bound(scores: list[float], seed: int | float) -> tuple[list[float], float]:
    """Compute the runner's unrounded mean even when the trial seed is far off."""
    try:
        gains = [score - seed for score in scores]
        return gains, math.fsum(gains) / len(gains)
    except OverflowError:
        # A search endpoint may overflow even for a valid finite summary.
        # Only the direction matters when comparing it to a finite mean.
        positive = sum(int(score) for score in scores) > seed * len(scores)
        return [], math.inf if positive else -math.inf


def _could_match_summary(scores: list[float], summary: Mapping[str, Any],
                         low: int | float, high: int | float) -> bool:
    """Rule out ranges of baselines without assuming the deviation is monotone."""
    # Gains and their unrounded mean are non-increasing as the baseline rises.
    largest, upper = _gains_at_bound(scores, low)
    smallest, lower = _gains_at_bound(scores, high)
    if not _runner._r(lower) <= summary["mean"] <= _runner._r(upper):
        return False
    n = len(scores)
    if n == 1 or not (math.isfinite(lower) and math.isfinite(upper)):
        return True

    # A mean rounded to 12 places can cover many distinct floats. Bound
    # each residual, then propagate the bounds through the runner's sample
    # deviation and interval calculations to prune even tiny gains.
    nearest, farthest = [], []
    for small, large in zip(smallest, largest):
        a, b = small - upper, large - lower
        nearest.append(max(a, -b, 0.0))
        farthest.append(max(abs(a), abs(b)))

    def deviation(residuals: list[float]) -> float:
        try:
            return math.sqrt(math.fsum(x ** 2 for x in residuals) / (n - 1))
        except OverflowError:
            return math.inf

    std_low, std_high = deviation(nearest), deviation(farthest)
    if not _runner._r(std_low) <= summary["std"] <= _runner._r(std_high):
        return False
    t = _runner.t_critical_95(n - 1)
    half_low, half_high = t * std_low / math.sqrt(n), t * std_high / math.sqrt(n)
    return (_runner._r(lower - half_high) <= summary["ci95_low"] <= _runner._r(upper - half_low)
            and _runner._r(lower + half_low) <= summary["ci95_high"] <= _runner._r(upper + half_high))


def _float_at_index(index: int) -> float:
    """Index consecutive finite binary64 values in increasing order, centered on zero."""
    magnitude = struct.unpack(">d", struct.pack(">Q", abs(index)))[0]
    return -magnitude if index < 0 else magnitude


def _search_baselines(samples: list[tuple[list[float], Mapping[str, Any]]],
                      limit: int, decode: Callable[[int], int | float]) -> bool:
    """Search representable baselines, accepting only a full runner replay."""
    # Very small deviations near a decimal rounding boundary can leave
    # trillions of indistinguishable candidates. Explore both sides fairly
    # and fail closed if we cannot establish a witness in bounded work.
    pending = deque([(-limit, limit)])
    for _ in range(_MAX_BASELINE_TRIALS):
        if not pending:
            break
        low, high = pending.popleft()
        # After zero, split at a third. Repeated halving of binary64
        # indices samples the same low bits near decimal rounding ties.
        pivot = 0 if low < 0 < high else low + (high - low) // 3
        seed = decode(pivot)
        try:
            if all(_runner.summarize([score - seed for score in scores]) == summary
                   for scores, summary in samples):
                return True
        except OverflowError:
            # Trial baselines can overflow even when the original one did not.
            pass
        for start, end in ((low, pivot - 1), (pivot + 1, high)):
            if start > end:
                continue
            first, last = decode(start), decode(end)
            if all(_could_match_summary(scores, summary, first, last) for scores, summary in samples):
                pending.append((start, end))
    return False


def _matches_original_seed_table(table: Mapping[str, Any],
                                 scored: Mapping[str, Mapping[int, _runner.RunRecord]]) -> bool:
    """Find one integer or floating-point baseline for all variants of a v1 target."""
    samples = []
    integer_limit = None
    empty = _runner.summarize([])
    for variant, summary in table.items():
        scores = [r.best_public_score for r in scored.get(variant, {}).values()
                  if r.best_public_score is not None]
        if (not isinstance(summary, Mapping) or summary.keys() != empty.keys()
                or not _is_count(summary["n"]) or summary["n"] != len(scores)):
            return False
        if not scores:
            if summary != empty:
                return False
            continue
        if not _finite(summary["mean"]):
            return False
        interval = (summary["std"], summary["ci95_low"], summary["ci95_high"])
        if len(scores) == 1:
            if any(value is not None for value in interval):
                return False
        elif not all(map(_finite, interval)):
            return False
        samples.append((scores, summary))
        # Only integer scores can distinguish integer subtraction from float
        # subtraction. Beyond this bound all gains exceed the saved mean in
        # magnitude and have the same sign.
        if integer_limit is None and any(type(score) is int for score in scores):
            integer_limit = 2 * (1 + math.ceil(max(map(abs, scores))) + math.ceil(abs(summary["mean"])))

    if integer_limit is not None and _search_baselines(samples, integer_limit, int):
        return True
    # Positive finite double bit patterns are contiguous up to the last
    # exponent before infinity. Include negative baselines symmetrically.
    return _search_baselines(samples, 0x7FEFFFFFFFFFFFFF, _float_at_index)


@dataclass
class _OriginalV1Comparisons:
    """Cross-check subprocess counts omitted by the original writer, within one target."""

    attempts: dict[tuple[str, int], int] = field(default_factory=dict)

    def restore_attempts(self, expected: dict[str, Any], summary: Mapping[str, Any],
                         variant: str, baseline: str) -> bool:
        usage = summary["paired_evaluation_use"]
        pairs = expected["paired_evaluation_use"]
        if len(usage) != len(pairs):
            return False
        for pair, saved in zip(pairs, usage):
            for side, arm in (("arm", variant), ("baseline", baseline)):
                count = saved[side][_SUBPROCESS_ATTEMPTS]
                pair[side][_SUBPROCESS_ATTEMPTS] = self.attempts.setdefault((arm, pair["seed"]), count)
        return True


def _comparison_supported(summary: object, variant: str, baseline: str,
                          scored: Mapping[str, Mapping[int, _runner.RunRecord]],
                          seeds: Sequence[int], seed_score: Any,
                          original: _OriginalV1Comparisons | None = None) -> bool:
    if not isinstance(summary, Mapping) or not _is_count(summary.get("n")):
        return False
    arm = scored.get(variant, {})
    try:
        if baseline == "seed":
            scores = [r.best_public_score for r in arm.values() if r.best_public_score is not None]
            if not _finite(seed_score):
                return False
            expected = _runner.summarize([score - seed_score for score in scores])
        else:
            pairs = summary.get("paired_seeds")
            if not isinstance(pairs, list) or any(type(seed) is not int for seed in pairs):
                return False
            for field_name in ("excluded", "paired_evaluation_use"):
                entries = summary.get(field_name)
                if not isinstance(entries, list) or any(
                    not isinstance(entry, Mapping) or type(entry.get("seed")) is not int
                    for entry in entries
                ):
                    return False
            if not _is_count(summary.get("pairs_with_unequal_evaluations")):
                return False
            for pair in summary["paired_evaluation_use"]:
                if (type(pair.get("evaluations_equal")) is not bool
                        or not _valid_counts(pair.get("arm"), _runner._EVALUATION_FIELDS)
                        or not _valid_counts(pair.get("baseline"), _runner._EVALUATION_FIELDS)):
                    return False
            expected = _runner._paired(arm, scored.get(baseline, {}), seeds)
            if original is not None and not original.restore_attempts(expected, summary, variant, baseline):
                return False
    except (OverflowError, ValueError):
        return False
    return summary == expected and all(
        value is None or _finite(summary[key]) for key, value in expected.items()
        if key in ("mean", "std", "ci95_low", "ci95_high"))


def _variant_for_arm(registry: AblationRegistry, arm: str):
    try:
        return registry.variant_for_arm(arm)
    except AblationRegistryError as exc:
        raise AblationResultsError(str(exc)) from exc


def _run_receipt(raw: Mapping[str, Any], target_id: str, registry: AblationRegistry,
                 executed: set[str], seeds: set[int], max_calls: int, max_evals: int,
                 duplicate_identities: set[tuple[str, str, int]] | None = None) -> dict[str, Any]:
    arm = raw.get("arm")
    try:
        variant = registry.variant_for_arm(arm) if isinstance(arm, str) else None
    except AblationRegistryError:
        variant = None
    status = raw.get("status") if raw.get("status") in _runner.RUN_STATUSES else _runner.STATUS_INVALID
    reason = raw.get("invalid_reason") if isinstance(raw.get("invalid_reason"), str) else None
    if raw.get("status") not in _runner.RUN_STATUSES:
        reason = _runner.REASON_UNKNOWN_STATUS
    counts = {name: raw.get(name) for name in (*_runner._SPEND_FIELDS, "provider_responses",
                                              *_runner._EVALUATION_FIELDS)}
    curve = raw.get("best_so_far")
    best = raw.get("best_public_score")
    if status != _runner.STATUS_INVALID:
        # Re-check the receipt; the runner already did, but a saved file can be edited.
        seed = raw.get("seed")
        if variant is None or arm not in executed or type(seed) is not int or seed not in seeds:
            status, reason = _runner.STATUS_INVALID, REASON_RECEIPT_UNEXPECTED
        elif (status == _runner.STATUS_COMPLETED and duplicate_identities
              and (variant.variant_id, target_id, seed) in duplicate_identities):
            status, reason = _runner.STATUS_INVALID, REASON_RECEIPT_UNEXPECTED
        elif not all(map(_is_count, counts.values())):
            status, reason = _runner.STATUS_INVALID, REASON_RECEIPT_INVALID_COUNT
        elif counts["llm_calls_used"] > max_calls or counts["evaluations_used"] > max_evals:
            status, reason = _runner.STATUS_INVALID, REASON_RECEIPT_OVER_BUDGET
        elif status == _runner.STATUS_COMPLETED and _curve_problem(curve, best, counts["evaluations_used"]):
            status, reason = _runner.STATUS_INVALID, REASON_RECEIPT_CURVE
    receipt = {
        "variant_id": variant.variant_id if variant is not None else None,
        "runner_arm": arm if isinstance(arm, str) else None,
        "target_id": target_id,
        "seed": raw.get("seed") if type(raw.get("seed")) is int else None,
        "status": status,
        "invalid_reason": reason,
        "offline_fixture": raw.get("offline_fixture") is not False,
        "genuine_model_run": run_is_genuine({**raw, "status": status}),
        "best_public_score": best if status == _runner.STATUS_COMPLETED and _finite(best) else None,
        "stop_reason": raw.get("stop_reason") if isinstance(raw.get("stop_reason"), str) else None,
    }
    for name, value in counts.items():
        receipt[name] = value if _is_count(value) else None
    return receipt


def _curve_problem(curve: object, best: object, evaluations: int) -> bool:
    if not isinstance(curve, list) or len(curve) != evaluations:
        return True
    seen = []
    for value in curve:
        if value is None:
            if seen:
                return True
            continue
        if not _finite(value):
            return True
        if seen and value < seen[-1]:
            return True
        seen.append(float(value))
    final = seen[-1] if seen else None
    if final is None or best is None:
        return final is not best
    return not _finite(best) or not math.isclose(float(best), final, rel_tol=0.0, abs_tol=_ABS_TOL)


def _fraction_limit(fraction: float, limit: int) -> int:
    # Take the ceiling without rounding the integer budget to a float.
    numerator, denominator = fraction.as_integer_ratio()
    return (numerator * limit + denominator - 1) // denominator


def _fraction_records(run: Mapping[str, Any], curve: Sequence[Any], max_evals: int) -> list[dict[str, Any]]:
    """Best-so-far public score after ``ceil(f * max_evaluations)`` evaluations.

    A run that stopped early keeps its last value; ``consumed`` is what the
    run had actually used at that point.
    """
    rows = []
    for fraction in BUDGET_FRACTIONS:
        target = _fraction_limit(fraction, max_evals)
        consumed = min(target, len(curve))
        score = curve[consumed - 1] if consumed > 0 else None
        rows.append({
            "variant_id": run["variant_id"],
            "target_id": run["target_id"],
            "seed": run["seed"],
            "budget_fraction": fraction,
            "score": float(score) if _finite(score) else None,
            "consumed_budget": {"unit": BUDGET_UNIT, "consumed": consumed, "limit": max_evals},
            "genuine_model_run": run["genuine_model_run"],
        })
    return rows


def curve_summaries(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Mean, sample std and 95% t interval per variant/target/fraction."""
    groups: dict[tuple[str, str, float], list[float]] = {}
    order: list[tuple[str, str, float]] = []
    for row in records:
        key = (row["variant_id"], row["target_id"], float(row["budget_fraction"]))
        if key not in groups:
            groups[key] = []
            order.append(key)
        if row.get("score") is not None:
            groups[key].append(float(row["score"]))
    summaries = []
    for key in sorted(order, key=lambda k: (k[1], k[0], k[2])):
        stats = _runner.summarize(groups[key])
        summaries.append({
            "variant_id": key[0], "target_id": key[1], "budget_fraction": key[2],
            "n": stats["n"], "mean_score": stats["mean"], "std_score": stats["std"],
            "ci95_low": stats["ci95_low"], "ci95_high": stats["ci95_high"],
        })
    return summaries


def figure8_coverage(registry: AblationRegistry, targets: Sequence[Mapping[str, Any]],
                     runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Which Figure 8 series each covered panel has completed runs for."""
    coverage: dict[str, Any] = {}
    for family, expected in registry.panel_variant_ids.items():
        family_targets = sorted(t["target_id"] for t in targets if t["target_family"] == family)
        if not family_targets:
            continue
        executed = sorted({r["variant_id"] for r in runs
                           if r["target_id"] in family_targets and r["status"] == _runner.STATUS_COMPLETED
                           and r["variant_id"] in expected})
        coverage[family] = {
            "target_ids": family_targets,
            "expected": list(expected),
            "executed": [v for v in expected if v in executed],
            "missing": [v for v in expected if v not in executed],
        }
    return coverage


# --------------------------------------------------------------------------
# Validation


def validate_ablation_results(record: object, *,
                              registry: AblationRegistry | None = None) -> ResultsValidation:
    """Check a results record for shape, budget, evidence and summary consistency."""
    if not isinstance(record, dict):
        return ResultsValidation(False, 0, (ResultsIssue("invalid_shape", "results must be an object"),))
    registry = registry or load_registry()
    issues: list[ResultsIssue] = []

    def issue(code: str, message: str) -> None:
        issues.append(ResultsIssue(code, message))

    if record.get("schema") != RESULTS_SCHEMA:
        issue("invalid_schema", f"schema must be {RESULTS_SCHEMA}")
    if record.get("budget_axis") != BUDGET_AXIS or record.get("budget_unit") != BUDGET_UNIT:
        issue("invalid_budget_axis", f"budget axis must be {BUDGET_AXIS} in {BUDGET_UNIT}")
    fractions = record.get("budget_fractions")
    if fractions != list(BUDGET_FRACTIONS) or not all(_is_budget_fraction(f) for f in fractions):
        issue("invalid_budget_fractions", f"budget_fractions must be {list(BUDGET_FRACTIONS)}")
    if record.get("source_parity_verified") is not False:
        issue("parity_claimed", "source_parity_verified must be false")
    targets = record.get("targets") if isinstance(record.get("targets"), list) else []
    target_values = [t.get("target_id") for t in targets if isinstance(t, Mapping)]
    target_ids = {value for value in target_values if isinstance(value, str)}
    if not targets or len(target_ids) != len(targets) or len(target_ids) != len(target_values):
        issue("invalid_targets", "targets must be a non-empty list of distinct target ids")
    sources = record.get("sources") if isinstance(record.get("sources"), list) else []
    source_maps = [s for s in sources if isinstance(s, Mapping)]
    limits: dict[str, Any] = {}
    declared_seeds: dict[str, list[int]] = {}
    seed_scores: dict[str, Any] = {}
    duplicate_sources = False
    for source in source_maps:
        source_target = source.get("target_id")
        if not isinstance(source_target, str):
            duplicate_sources = True
            continue
        if source_target in limits:
            duplicate_sources = True
        limits[source_target] = source.get("max_evaluations")
        seed_score = source.get("seed_public_score")
        if seed_score is not None and not _finite(seed_score):
            issue("invalid_seed_score", "seed_public_score must be finite or null")
        seed_scores[source_target] = seed_score
        source_seeds = source.get("seeds")
        if not isinstance(source_seeds, list) or not source_seeds or any(type(seed) is not int for seed in source_seeds) \
                or len(source_seeds) != len(set(source_seeds)):
            issue("invalid_source_seeds", "each source needs distinct integer seeds")
            declared_seeds[source_target] = []
        else:
            declared_seeds[source_target] = source_seeds
    if duplicate_sources or set(limits) != target_ids or len(source_maps) != len(target_ids):
        issue("invalid_sources", "every target needs exactly one source")
    variant_ids = set(registry.variant_ids)
    runs = record.get("runs") if isinstance(record.get("runs"), list) else []
    records = record.get("records") if isinstance(record.get("records"), list) else []
    _validate_evidence(record.get("evidence"), sources, runs, records, issue)
    # Only the original layout omits both fields throughout the file. An
    # explicit null baseline or a partially edited record stays on the strict path.
    original_v1 = (all("seed_public_score" not in source for source in source_maps)
                   and all(isinstance(run, Mapping) and _SUBPROCESS_ATTEMPTS not in run for run in runs))
    evaluation_fields = tuple(name for name in _runner._EVALUATION_FIELDS
                              if not original_v1 or name != _SUBPROCESS_ATTEMPTS)
    scored_by_target: dict[str, dict[str, dict[int, _runner.RunRecord]]] = {}
    completed: set[tuple[str, str, int]] = set()
    for run in runs:
        if not isinstance(run, Mapping):
            issue("invalid_run", "run must be an object")
            continue
        if run.get("status") not in _runner.RUN_STATUSES:
            issue("invalid_run_status", "run status must be a runner status")
        if run.get("status") == _runner.STATUS_INVALID and not run.get("invalid_reason"):
            issue("missing_invalid_reason", "an invalid run needs a typed invalid_reason")
        score = run.get("best_public_score")
        has_score = _finite(score)
        if score is not None and not has_score:
            issue("invalid_run_score", "best_public_score must be finite or null")
        if run.get("status") == _runner.STATUS_COMPLETED:
            variant_id, target_id, seed = run.get("variant_id"), run.get("target_id"), run.get("seed")
            if not isinstance(variant_id, str) or variant_id not in variant_ids or not isinstance(target_id, str) \
                    or target_id not in target_ids:
                issue("invalid_run_identity", "completed run needs a registered variant and declared target")
            target_seeds = declared_seeds.get(target_id, []) if isinstance(target_id, str) else []
            if type(seed) is not int or seed not in target_seeds:
                issue("invalid_run_seed", "completed run seed must be a declared integer seed for its target")
            if isinstance(variant_id, str) and isinstance(target_id, str) and type(seed) is int:
                identity = (variant_id, target_id, seed)
                if identity in completed:
                    issue("duplicate_completed_run", "completed variant/target/seed identities must be unique")
                completed.add(identity)
                if has_score:
                    scored = scored_by_target.setdefault(target_id, {})
                    if not _valid_counts(run, _runner._SPEND_FIELDS):
                        issue("invalid_run_spend", "scored runs require non-negative integer provider spend")
                    elif not _valid_counts(run, evaluation_fields):
                        issue("invalid_run_evaluations", "scored runs require non-negative integer evaluation counts")
                    else:
                        _index_score(scored, run)
    comparisons = record.get("comparisons", {})
    for target_id in target_ids:
        tables = comparisons.get(target_id, {}) if isinstance(comparisons, Mapping) else None
        if not isinstance(tables, Mapping):
            issue("unsupported_comparison", "target comparisons must be an object")
            continue
        original = _OriginalV1Comparisons() if original_v1 else None
        scored = scored_by_target.get(target_id, {})
        for key, table in tables.items():
            if not isinstance(key, str) or not key.startswith("vs_") or not isinstance(table, Mapping):
                issue("unsupported_comparison", "expected a comparison table keyed by baseline")
                continue
            if original is not None and key == "vs_seed":
                if not _matches_original_seed_table(table, scored):
                    issue("unsupported_comparison", f"{target_id} vs_seed could not verify a common seed score")
                continue
            for variant, summary in table.items():
                if not _comparison_supported(summary, variant, key[3:], scored,
                                             declared_seeds.get(target_id, []), seed_scores.get(target_id),
                                             original):
                    issue("unsupported_comparison", f"{target_id} {variant} {key} lacks matching scored runs")
    seen = set()
    for row in records:
        if not isinstance(row, Mapping):
            issue("invalid_record", "record must be an object")
            continue
        variant_id, target_id, seed = row.get("variant_id"), row.get("target_id"), row.get("seed")
        valid_identity = isinstance(variant_id, str) and isinstance(target_id, str) and type(seed) is int
        key = (variant_id, target_id, seed) if valid_identity else None
        if not valid_identity:
            issue("invalid_record_identity", "fraction row needs string variant/target ids and an integer seed")
        if key is None or key not in completed:
            issue("record_without_completed_run", "every record must come from a completed run")
        if key is not None and seed not in declared_seeds.get(target_id, []):
            issue("invalid_record_seed", "fraction row seed must be declared for its target")
        fraction = row.get("budget_fraction")
        if not _is_budget_fraction(fraction):
            issue("invalid_budget_fraction", "budget_fraction must be a declared fraction")
        elif key is not None:
            full_key = (*key, float(fraction))
            if full_key in seen:
                issue("duplicate_record", "duplicate variant/target/seed/fraction record")
            seen.add(full_key)
        score = row.get("score")
        if score is not None and not _finite(score):
            issue("invalid_score", "score must be finite or null")
        budget = row.get("consumed_budget")
        if not isinstance(budget, Mapping) or budget.get("unit") != BUDGET_UNIT:
            issue("invalid_consumed_budget", f"consumed_budget must be in {BUDGET_UNIT}")
            continue
        consumed, limit = budget.get("consumed"), budget.get("limit")
        if type(consumed) is not int or type(limit) is not int or consumed < 0 or limit < 1:
            issue("invalid_consumed_budget", "consumed and limit must be ints")
        elif consumed > limit or (isinstance(target_id, str) and limit != limits.get(target_id)):
            issue("budget_exceeds_limit", "consumed must not exceed the source's max_evaluations")
        elif _is_budget_fraction(fraction) and consumed > _fraction_limit(fraction, limit):
            issue("budget_fraction_exceeded", "consumed exceeds the budget fraction")
    _validate_summaries(record.get("curve_summaries"), records, issue)
    for gap in record.get("gaps", []) if isinstance(record.get("gaps"), list) else []:
        if isinstance(gap, Mapping) and any(isinstance(r, Mapping) and r.get("variant_id") == gap.get("variant_id")
                                            and r.get("target_id") == gap.get("target_id") for r in records):
            issue("gap_has_records", "a gap variant must not have scored records")
    clean_runs = [r for r in runs if isinstance(r, Mapping)]
    clean_targets = [t for t in targets if isinstance(t, Mapping)]
    try:
        expected_cov = figure8_coverage(registry, clean_targets, clean_runs)
    except (KeyError, TypeError):
        expected_cov = None
    if record.get("figure8_coverage") != expected_cov:
        issue("figure8_coverage_mismatch", "figure8_coverage must match the completed runs")
    elif record.get("figure8_complete") is not (bool(expected_cov) and all(
            not p["missing"] for p in expected_cov.values())):
        issue("figure8_complete_mismatch", "figure8_complete must match the coverage")
    return ResultsValidation(not issues, len(records), tuple(issues))


def _validate_evidence(evidence: object, sources: Sequence[Any], runs: Sequence[Any],
                       records: Sequence[Any], issue) -> None:
    if not isinstance(evidence, Mapping):
        issue("missing_evidence", "evidence labels are required")
        return
    offline = evidence.get("offline_fixture")
    live = evidence.get("live_model_verified")
    genuine = evidence.get("genuine_model_run")
    if type(offline) is not bool or type(live) is not bool or type(genuine) is not bool:
        issue("invalid_evidence", "evidence labels must be booleans")
        return
    source_maps = [s for s in sources if isinstance(s, Mapping)]
    source_offline = [s.get("offline_fixture") for s in source_maps]
    if any(value is not offline for value in source_offline):
        issue("mixed_evidence_sources", "every source must share the record's offline_fixture label")
    any_genuine_run = any(isinstance(r, Mapping) and r.get("genuine_model_run") is True for r in runs)
    if offline and (live or genuine or any_genuine_run):
        issue("fixture_presented_as_live", "an offline-fixture record cannot carry genuine or live labels")
    if genuine and not any_genuine_run:
        issue("unsupported_genuine_label", "genuine_model_run needs at least one genuine run")
    if live and not all(s.get("live_model_verified") is True for s in source_maps):
        issue("unsupported_live_label", "live_model_verified needs every source live-verified")
    for run in runs:
        if isinstance(run, Mapping) and run.get("genuine_model_run") is True and \
                (run.get("offline_fixture") is not False or run.get("status") == _runner.STATUS_INVALID
                 or not isinstance(run.get("provider_responses"), int) or run["provider_responses"] < 1):
            issue("unsupported_run_genuine_label", "a genuine run must be non-fixture with provider responses")
            break
    expected_label = (_runner.EVIDENCE_OFFLINE_FIXTURE if offline else
                      _runner.EVIDENCE_LIVE_RESPONSES if genuine else _runner.EVIDENCE_NO_RESPONSE)
    if evidence.get("evidence_label") != expected_label:
        issue("evidence_label_mismatch", f"evidence_label must be {expected_label}")
    if any(isinstance(r, Mapping) and r.get("genuine_model_run") is True and offline for r in records):
        issue("fixture_presented_as_live", "fixture records cannot be labelled genuine")


def _validate_summaries(value: object, records: Sequence[Any], issue) -> None:
    if not isinstance(value, list):
        issue("invalid_curve_summaries", "curve_summaries must be a list")
        return
    clean = [r for r in records if isinstance(r, Mapping) and isinstance(r.get("variant_id"), str)
             and isinstance(r.get("target_id"), str) and _is_budget_fraction(r.get("budget_fraction"))]
    try:
        expected = curve_summaries(clean)
    except (KeyError, TypeError, ValueError, OverflowError):
        issue("invalid_records", "records cannot be summarized")
        return
    if len(expected) != len(value):
        issue("curve_summary_count_mismatch", "one curve summary per variant/target/fraction")
        return
    for want, got in zip(expected, value):
        if (not isinstance(got, Mapping)
                or not _is_budget_fraction(got.get("budget_fraction"))
                or not _is_count(got.get("n"))
                or any(got.get(k) != want[k] for k in ("variant_id", "target_id", "budget_fraction", "n"))):
            issue("curve_summary_identity_mismatch", "curve summaries must match the records")
            return
        for name in ("mean_score", "std_score", "ci95_low", "ci95_high"):
            if (want[name] is None) != (got.get(name) is None) or (
                    want[name] is not None and not _close(got.get(name), want[name])):
                issue("curve_summary_value_mismatch", f"{name} must match the records")
                return


# --------------------------------------------------------------------------
# IO and helpers


def write_ablation_results(record: Mapping[str, Any], path: str | Path) -> Path:
    """Write the record as canonical JSON (sorted keys, LF, no NaN)."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n"
    with open(out, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return out


def load_ablation_results(path: str | Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AblationResultsError("results file must hold a JSON object")
    return copy.deepcopy(data)


def _is_budget_fraction(value: object) -> bool:
    # These quarters are exactly representable and serve as grouping keys.
    return type(value) in (int, float) and value in BUDGET_FRACTIONS


def _finite(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # JSON integers may exceed the float range used by the runner.
        return False


def _close(a: object, b: object) -> bool:
    return _finite(a) and _finite(b) and math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=_ABS_TOL)
