"""Declared AlphaEvolve Figure 8 ablations and their config transforms.

The registry (``alphaevolve_ablations.json``) names every ablation variant of
arXiv:2506.13131 §4 / Fig. 8, describes it, and maps it onto one arm of the
equal-budget runner (:mod:`libreevolve.tools.ablation_runner`) together with
a declarative config transform:

========================  ================  ==================================
Variant                   Runner arm        Transform
========================  ================  ==================================
``full_system``           ``full``          identity
``no_evolution``          ``no_evolution``  runner-native Best-of-N
``no_context_in_prompt``  ``no_context``    gap (no Config switch yet)
``no_meta_prompt_...``    ``no_meta_...``   ``meta_prompt_interval = 0``
``no_full_file_...``      ``no_full_file``  gap (no single-function scope)
``small_base_llm_only``   ``small_llm_..``  backends restricted to small model
========================  ================  ==================================

The registry never runs anything. :func:`check_runner_parity` asserts that the
declared transforms produce exactly the overrides the runner plans, so the two
cannot drift. :func:`validate_controlled_comparison` checks that a saved
comparison report (from the runner, or from the loss-only reference harness in
:mod:`libreevolve.tools.ablation_comparison`) was an equal-budget controlled
comparison and carries its evidence labels unchanged; it never upgrades a
label. Nothing here claims parity with, or reproduction of, the paper.

Run ``python -m libreevolve.problems.benchmarks.ablation_registry --help`` for
the module CLI (``list``, ``validate``, ``check``, ``results``, ``exhibits``).
Wiring it into ``libreevolve`` itself is a follow-up for after #254.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from libreevolve.tools import ablation_comparison as _comparison
from libreevolve.tools import ablation_runner as _runner
from libreevolve.tools.model_comparison import small_model_backends

REGISTRY_PATH = Path(__file__).with_name("alphaevolve_ablations.json")
REGISTRY_SCHEMA = "libreevolve.ablation_registry.v1"
CONTROLLED_COMPARISON_SCHEMA = "libreevolve.ablation_controlled_comparison_check.v1"
SOURCE_PAPER_ID = "2506.13131"

EXECUTION_LOOP = _runner.KIND_LOOP
EXECUTION_BEST_OF_N = _runner.KIND_BEST_OF_N
EXECUTION_GAP = _runner.KIND_GAP
EXECUTIONS = (EXECUTION_LOOP, EXECUTION_BEST_OF_N, EXECUTION_GAP)

OP_IDENTITY = "identity"
OP_BEST_OF_N = "runner_best_of_n"
OP_SET = "set"
OP_SMALL_MODEL = "restrict_backends_to_small_model"
OP_GAP = "gap"
TRANSFORM_OPS = (OP_IDENTITY, OP_BEST_OF_N, OP_SET, OP_SMALL_MODEL, OP_GAP)
_EXECUTION_BY_OP = {
    OP_IDENTITY: EXECUTION_LOOP,
    OP_BEST_OF_N: EXECUTION_BEST_OF_N,
    OP_SET: EXECUTION_LOOP,
    OP_SMALL_MODEL: EXECUTION_LOOP,
    OP_GAP: EXECUTION_GAP,
}

STATUS_IMPLEMENTED = "implemented"
STATUS_DEFINITION_ONLY = "definition_only"
ROLE_BASELINE = "baseline"
ROLE_ABLATION = "ablation"

_ID_RE = re.compile(r"[a-z][a-z0-9_]{1,79}")
_REQUIRED_TEXT = ("name", "paper_label", "description", "rationale")


class AblationRegistryError(ValueError):
    """The registry file or a requested transform is not acceptable."""


@dataclass(frozen=True)
class RegistryIssue:
    code: str
    message: str
    variant_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "variant_id": self.variant_id}


@dataclass(frozen=True)
class RegistryValidation:
    ok: bool
    variant_count: int
    issues: tuple[RegistryIssue, ...]


@dataclass(frozen=True)
class AblationVariant:
    """One declared ablation: what it disables and how the config changes."""

    variant_id: str
    name: str
    paper_label: str
    variant_role: str
    runner_arm: str
    execution: str
    status: str
    config_transform: Mapping[str, Any]
    disable_components: tuple[str, ...]
    description: str
    rationale: str

    @property
    def runnable(self) -> bool:
        return self.execution != EXECUTION_GAP

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.variant_id,
            "name": self.name,
            "paper_label": self.paper_label,
            "variant_role": self.variant_role,
            "runner_arm": self.runner_arm,
            "execution": self.execution,
            "status": self.status,
            "config_transform": copy.deepcopy(dict(self.config_transform)),
            "disable_components": list(self.disable_components),
            "description": self.description,
        }


@dataclass(frozen=True)
class AblationRegistry:
    variants: tuple[AblationVariant, ...]
    panel_variant_ids: Mapping[str, tuple[str, ...]]
    reference_mode: str
    comparison_modes: tuple[str, ...]
    sha256: str

    def variant(self, variant_id: str) -> AblationVariant:
        for variant in self.variants:
            if variant.variant_id == variant_id:
                return variant
        raise AblationRegistryError(f"unknown ablation variant {variant_id!r}")

    def variant_for_arm(self, runner_arm: str) -> AblationVariant:
        for variant in self.variants:
            if variant.runner_arm == runner_arm:
                return variant
        raise AblationRegistryError(f"no registered variant for runner arm {runner_arm!r}")

    @property
    def variant_ids(self) -> tuple[str, ...]:
        return tuple(v.variant_id for v in self.variants)

    @property
    def baseline(self) -> AblationVariant:
        return next(v for v in self.variants if v.variant_role == ROLE_BASELINE)


@dataclass(frozen=True)
class TransformResult:
    """A variant applied to a base config: overrides, or a documented gap."""

    variant_id: str
    runner_arm: str
    execution: str
    overrides: Mapping[str, Any] = field(default_factory=dict)
    config_values: Mapping[str, Any] | None = None
    gap_reason: str | None = None

    @property
    def runnable(self) -> bool:
        return self.execution != EXECUTION_GAP


# --------------------------------------------------------------------------
# Loading and validation


def load_registry(path: str | Path = REGISTRY_PATH) -> AblationRegistry:
    """Load and validate the registry; raise with every issue when invalid."""
    data = _read_json(Path(path))
    validation = validate_registry_data(data)
    if not validation.ok:
        detail = "; ".join(f"{i.code}: {i.message}" for i in validation.issues)
        raise AblationRegistryError(f"ablation registry is invalid: {detail}")
    variants = tuple(_variant_from_json(v) for v in data["variants"])
    controlled = data["controlled_comparison"]
    return AblationRegistry(
        variants=variants,
        panel_variant_ids={k: tuple(v) for k, v in data["panel_variant_ids"].items()},
        reference_mode=controlled["reference_mode"],
        comparison_modes=tuple(controlled["modes"]),
        sha256=_runner._sha256_json(data),
    )


def validate_registry(path: str | Path = REGISTRY_PATH) -> RegistryValidation:
    try:
        data = _read_json(Path(path))
    except AblationRegistryError as exc:
        return RegistryValidation(False, 0, (RegistryIssue("read_error", str(exc)),))
    return validate_registry_data(data)


def validate_registry_data(data: object) -> RegistryValidation:
    """Check the registry shape, its runner mapping and its transforms."""
    issues: list[RegistryIssue] = []
    if not isinstance(data, dict):
        return RegistryValidation(False, 0, (RegistryIssue("invalid_shape", "registry must be an object"),))
    if data.get("schema") != REGISTRY_SCHEMA:
        issues.append(RegistryIssue("invalid_schema", f"schema must be {REGISTRY_SCHEMA}"))
    if data.get("source_paper_id") != SOURCE_PAPER_ID:
        issues.append(RegistryIssue("invalid_source", f"source_paper_id must be {SOURCE_PAPER_ID}"))
    runner = data.get("runner")
    if not isinstance(runner, dict) or runner.get("report_kind") != _runner.REPORT_KIND \
            or runner.get("spec_kind") != _runner.SPEC_KIND:
        issues.append(RegistryIssue("invalid_runner", "runner must name the current runner spec and report kinds"))
    variants = data.get("variants")
    if not isinstance(variants, list) or not variants:
        issues.append(RegistryIssue("invalid_variants", "variants must be a non-empty list"))
        return RegistryValidation(False, 0, tuple(issues))
    fields = _runner._config_field_names()
    seen_ids: set[str] = set()
    seen_arms: set[str] = set()
    baselines = 0
    for index, variant in enumerate(variants):
        vid = variant.get("id") if isinstance(variant, dict) and isinstance(variant.get("id"), str) \
            else f"variant_{index}"
        if not isinstance(variant, dict):
            issues.append(RegistryIssue("invalid_variant", "variant must be an object", vid))
            continue
        if _ID_RE.fullmatch(vid) is None:
            issues.append(RegistryIssue("invalid_variant_id", "variant id must be snake_case", vid))
        if vid in seen_ids:
            issues.append(RegistryIssue("duplicate_variant", "duplicate variant id", vid))
        seen_ids.add(vid)
        _validate_variant(variant, vid, fields, issues)
        arm = variant.get("runner_arm")
        if isinstance(arm, str):
            if arm in seen_arms:
                issues.append(RegistryIssue("duplicate_runner_arm", f"runner arm {arm!r} mapped twice", vid))
            seen_arms.add(arm)
        if variant.get("variant_role") == ROLE_BASELINE:
            baselines += 1
    for arm in sorted(set(_runner.ALL_ARMS) - seen_arms):
        issues.append(RegistryIssue("unmapped_runner_arm", f"runner arm {arm!r} has no registered variant"))
    if baselines != 1:
        issues.append(RegistryIssue("invalid_baseline_count", "registry must declare exactly one baseline"))
    _validate_panels(data.get("panel_variant_ids"), seen_ids, variants, issues)
    _validate_controlled(data.get("controlled_comparison"), issues)
    return RegistryValidation(not issues, len(variants), tuple(issues))


def _validate_variant(variant: Mapping[str, Any], vid: str, fields: frozenset[str],
                      issues: list[RegistryIssue]) -> None:
    for name in _REQUIRED_TEXT:
        value = variant.get(name)
        if not isinstance(value, str) or not value.strip():
            issues.append(RegistryIssue(f"missing_{name}", f"{name} is required", vid))
    role = variant.get("variant_role")
    if role not in (ROLE_BASELINE, ROLE_ABLATION):
        issues.append(RegistryIssue("invalid_variant_role", "variant_role must be baseline or ablation", vid))
    arm = variant.get("runner_arm")
    if arm not in _runner.ALL_ARMS:
        issues.append(RegistryIssue("invalid_runner_arm", f"runner_arm must be one of {list(_runner.ALL_ARMS)}", vid))
    execution = variant.get("execution")
    if execution not in EXECUTIONS:
        issues.append(RegistryIssue("invalid_execution", f"execution must be one of {list(EXECUTIONS)}", vid))
    status = variant.get("status")
    expected_status = STATUS_DEFINITION_ONLY if execution == EXECUTION_GAP else STATUS_IMPLEMENTED
    if status != expected_status:
        issues.append(RegistryIssue("invalid_status", f"status must be {expected_status} for execution {execution!r}", vid))
    components = variant.get("disable_components")
    if not isinstance(components, list) or not all(isinstance(c, str) and c for c in components):
        issues.append(RegistryIssue("invalid_disable_components", "disable_components must list non-empty strings", vid))
    elif role == ROLE_BASELINE and components:
        issues.append(RegistryIssue("unexpected_disabled_component", "the baseline disables nothing", vid))
    elif role == ROLE_ABLATION and not components:
        issues.append(RegistryIssue("missing_disabled_component", "an ablation disables at least one component", vid))
    citations = variant.get("paper_citations")
    if not isinstance(citations, list) or SOURCE_PAPER_ID not in citations:
        issues.append(RegistryIssue("missing_citation", f"paper_citations must include {SOURCE_PAPER_ID}", vid))
    transform = variant.get("config_transform")
    if not isinstance(transform, dict) or transform.get("op") not in TRANSFORM_OPS:
        issues.append(RegistryIssue("invalid_config_transform", f"config_transform.op must be one of {list(TRANSFORM_OPS)}", vid))
        return
    op = transform["op"]
    if _EXECUTION_BY_OP[op] != execution:
        issues.append(RegistryIssue("transform_execution_mismatch",
                                    f"transform {op!r} implies execution {_EXECUTION_BY_OP[op]!r}", vid))
    if role == ROLE_BASELINE and op != OP_IDENTITY:
        issues.append(RegistryIssue("baseline_not_identity", "the baseline transform must be identity", vid))
    if op == OP_GAP:
        reason = transform.get("gap_reason")
        if not isinstance(reason, str) or not reason.strip():
            issues.append(RegistryIssue("missing_gap_reason", "a gap transform must say why it is not run", vid))
    if op == OP_SET:
        values = transform.get("values")
        if not isinstance(values, dict) or not values:
            issues.append(RegistryIssue("invalid_set_values", "set transform needs a non-empty values object", vid))
            return
        unknown = sorted(set(values) - fields)
        if unknown:
            issues.append(RegistryIssue("unknown_config_field", f"set touches unknown Config fields {unknown}", vid))
        forbidden = sorted(set(values) & _runner.FORBIDDEN_ARM_KEYS)
        if forbidden:
            issues.append(RegistryIssue("budget_key_override",
                                        f"set touches shared budget/evaluator keys {forbidden}", vid))
        positive = transform.get("requires_positive_base")
        if positive is not None and positive not in values:
            issues.append(RegistryIssue("invalid_requires_positive_base",
                                        "requires_positive_base must name a set field", vid))


def _validate_panels(value: object, ids: set[str], variants: list, issues: list[RegistryIssue]) -> None:
    if not isinstance(value, dict) or not value:
        issues.append(RegistryIssue("invalid_panel_variant_ids", "panel_variant_ids must be a non-empty object"))
        return
    baseline = next((v.get("id") for v in variants
                     if isinstance(v, dict) and v.get("variant_role") == ROLE_BASELINE), None)
    for panel, members in value.items():
        if not isinstance(panel, str) or _ID_RE.fullmatch(panel) is None:
            issues.append(RegistryIssue("invalid_panel_id", "panel ids must be snake_case"))
            continue
        if not isinstance(members, list) or len(set(members)) != len(members) or not members:
            issues.append(RegistryIssue("invalid_panel_members", f"panel {panel} must list distinct variant ids"))
            continue
        unknown = sorted(m for m in members if m not in ids)
        if unknown:
            issues.append(RegistryIssue("unknown_panel_variant", f"panel {panel} names unknown variants {unknown}"))
        if baseline is not None and members[0] != baseline:
            issues.append(RegistryIssue("panel_baseline_first", f"panel {panel} must list the baseline first"))


def _validate_controlled(value: object, issues: list[RegistryIssue]) -> None:
    if not isinstance(value, dict):
        issues.append(RegistryIssue("invalid_controlled_comparison", "controlled_comparison must be an object"))
        return
    if value.get("report_kind") != _comparison.REPORT_KIND:
        issues.append(RegistryIssue("invalid_controlled_report_kind",
                                    f"report_kind must be {_comparison.REPORT_KIND}"))
    modes = value.get("modes")
    if not isinstance(modes, dict) or tuple(modes) != _comparison.MODES \
            or not all(isinstance(t, str) and t.strip() for t in modes.values()):
        issues.append(RegistryIssue("invalid_controlled_modes",
                                    f"modes must describe {list(_comparison.MODES)} in order"))
    if value.get("reference_mode") != _comparison.REFERENCE_MODE:
        issues.append(RegistryIssue("invalid_reference_mode",
                                    f"reference_mode must be {_comparison.REFERENCE_MODE}"))
    if value.get("controls") != list(_comparison.CONTROLS):
        issues.append(RegistryIssue("invalid_controls", f"controls must be {list(_comparison.CONTROLS)}"))


def _variant_from_json(data: Mapping[str, Any]) -> AblationVariant:
    return AblationVariant(
        variant_id=data["id"], name=data["name"], paper_label=data["paper_label"],
        variant_role=data["variant_role"], runner_arm=data["runner_arm"],
        execution=data["execution"], status=data["status"],
        config_transform=copy.deepcopy(data["config_transform"]),
        disable_components=tuple(data["disable_components"]),
        description=data["description"], rationale=data["rationale"],
    )


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AblationRegistryError(f"failed to read registry: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AblationRegistryError(f"invalid registry JSON: {exc.msg}") from exc


# --------------------------------------------------------------------------
# Config transforms


def apply_config_transform(variant: AblationVariant, base_config: Mapping[str, Any], *,
                           small_model: str | None = None) -> TransformResult:
    """Apply a variant's declared transform to ``base_config``.

    Returns the overrides and resulting config values, or a documented gap
    when the variant cannot differ from ``full`` for this base config. Never
    touches shared budget or evaluator keys (the registry refuses those).
    """
    if not isinstance(base_config, Mapping):
        raise AblationRegistryError("base_config must be a mapping of Config fields")
    base = copy.deepcopy(dict(base_config))
    transform = variant.config_transform
    op = transform["op"]

    def runnable(overrides: Mapping[str, Any]) -> TransformResult:
        values = copy.deepcopy(base)
        values.update(copy.deepcopy(dict(overrides)))
        return TransformResult(variant.variant_id, variant.runner_arm, variant.execution,
                               dict(overrides), values)

    def gap(reason: str) -> TransformResult:
        return TransformResult(variant.variant_id, variant.runner_arm, EXECUTION_GAP, {}, None, reason)

    if op in (OP_IDENTITY, OP_BEST_OF_N):
        return runnable({})
    if op == OP_GAP:
        return gap(str(transform["gap_reason"]))
    if op == OP_SET:
        positive = transform.get("requires_positive_base")
        if positive is not None:
            current = base.get(positive, 0)
            if type(current) is not int or current <= 0:
                return gap(f"base {positive} is not positive, so this variant would equal full")
        return runnable(dict(transform["values"]))
    if op == OP_SMALL_MODEL:
        backends = base.get("backends")
        if small_model is None:
            return gap("no small_model declared")
        if not isinstance(backends, list) or len(backends) < 2:
            return gap("base backends is not an ensemble of two or more backends")
        if base.get("llm_role_backend_indices"):
            return gap("llm_role_backend_indices cannot be remapped safely")
        selected = small_model_backends(backends, small_model)
        if not selected:
            raise AblationRegistryError(f"small_model {small_model!r} is not in base backends")
        if len(selected) == len(backends):
            return gap("every backend is the small model")
        return runnable({"backends": selected})
    raise AblationRegistryError(f"unknown transform op {op!r}")


def runner_spec_for(registry: AblationRegistry, variant_ids: Sequence[str], *,
                    base_config: Mapping[str, Any], seeds: Sequence[int], max_llm_calls: int,
                    max_evaluations: int, small_model: str | None = None,
                    allow_non_local_providers: bool = False) -> _runner.AblationSpec:
    """Build a runner spec whose arms are the named registry variants."""
    arms = tuple(registry.variant(v).runner_arm for v in variant_ids)
    return _runner.AblationSpec(
        base_config=dict(base_config), seeds=tuple(seeds), max_llm_calls=max_llm_calls,
        max_evaluations=max_evaluations, arms=arms, small_model=small_model,
        allow_non_local_providers=allow_non_local_providers)


def check_runner_parity(registry: AblationRegistry, base_config: Mapping[str, Any], *,
                        small_model: str | None = None) -> list[RegistryIssue]:
    """Compare every declared transform with the runner's own arm plan.

    An empty list means the registry and the runner agree on which variants
    run, how they run and which overrides they apply for this base config.
    """
    spec = _runner.AblationSpec(base_config=dict(base_config), seeds=(0,), max_llm_calls=1,
                                max_evaluations=2, small_model=small_model)
    issues: list[RegistryIssue] = []
    for plan in _runner.plan_arms(spec):
        variant = registry.variant_for_arm(plan.name)
        result = apply_config_transform(variant, base_config, small_model=small_model)
        if result.execution != plan.kind:
            issues.append(RegistryIssue("runner_execution_mismatch",
                                        f"registry {result.execution!r} != runner {plan.kind!r}",
                                        variant.variant_id))
        elif _runner._json_safe(result.overrides) != _runner._json_safe(plan.overrides):
            issues.append(RegistryIssue("runner_override_mismatch",
                                        "registry overrides differ from the runner plan",
                                        variant.variant_id))
        elif result.config_values is not None and \
                _runner._sha256_json(result.config_values) != plan.config_sha256():
            issues.append(RegistryIssue("runner_config_mismatch",
                                        "registry config hash differs from the runner plan",
                                        variant.variant_id))
    return issues


# --------------------------------------------------------------------------
# Controlled-comparison check


@dataclass(frozen=True)
class ControlledComparisonCheck:
    """Whether a saved report is an equal-budget controlled comparison."""

    report_kind: str | None
    equal_budget: bool
    arms: tuple[str, ...]
    evidence_label: str | None
    genuine_model_run: bool
    live_model_verified: bool
    issues: tuple[RegistryIssue, ...]

    @property
    def ok(self) -> bool:
        return self.equal_budget and not self.issues

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": CONTROLLED_COMPARISON_SCHEMA,
            "report_kind": self.report_kind,
            "ok": self.ok,
            "equal_budget": self.equal_budget,
            "arms": list(self.arms),
            "evidence_label": self.evidence_label,
            "genuine_model_run": self.genuine_model_run,
            "live_model_verified": self.live_model_verified,
            "issues": [i.to_json() for i in self.issues],
        }


def validate_controlled_comparison(report: object,
                                   registry: AblationRegistry | None = None) -> ControlledComparisonCheck:
    """Check a runner or loss-only harness report for an equal-budget design.

    Evidence labels are recomputed from the runs and may only be lowered: a
    report that claims more than its runs support gets an issue and the
    lower label.
    """
    if not isinstance(report, dict):
        return ControlledComparisonCheck(None, False, (), None, False, False,
                                         (RegistryIssue("invalid_shape", "report must be an object"),))
    kind = report.get("kind")
    if kind == _runner.REPORT_KIND:
        return _check_runner_report(report, registry or load_registry())
    if kind == _comparison.REPORT_KIND:
        return _check_comparison_report(report)
    return ControlledComparisonCheck(kind if isinstance(kind, str) else None, False, (), None, False, False,
                                     (RegistryIssue("unknown_report_kind", f"unsupported report kind {kind!r}"),))


def _check_runner_report(report: Mapping[str, Any], registry: AblationRegistry) -> ControlledComparisonCheck:
    issues: list[RegistryIssue] = []
    budget = report.get("budget_verification")
    required = ("max_llm_calls", "max_evaluations", "seeds", "shared_budget_sha256",
                "evaluator_identity_sha256", "arms_verified")
    if not isinstance(budget, Mapping) or any(k not in budget for k in required):
        issues.append(RegistryIssue("missing_budget_verification",
                                    "runner report has no complete budget_verification"))
        budget = {}
    arms_section = report.get("arms") if isinstance(report.get("arms"), Mapping) else {}
    executed = sorted(name for name, arm in arms_section.items()
                      if isinstance(arm, Mapping) and arm.get("executed") is True)
    for name in sorted(arms_section):
        try:
            registry.variant_for_arm(name)
        except AblationRegistryError:
            issues.append(RegistryIssue("unregistered_arm", f"runner arm {name!r} is not in the registry"))
    if budget and sorted(budget.get("arms_verified", [])) != executed:
        issues.append(RegistryIssue("unverified_arm", "executed arms differ from budget-verified arms"))
    runs = report.get("runs") if isinstance(report.get("runs"), list) else []
    cap_calls, cap_evals = budget.get("max_llm_calls"), budget.get("max_evaluations")
    for run in runs:
        if not isinstance(run, Mapping):
            issues.append(RegistryIssue("invalid_run", "run must be an object"))
            continue
        calls, evals = run.get("llm_calls_used"), run.get("evaluations_used")
        if type(calls) is not int or type(evals) is not int or calls < 0 or evals < 0:
            issues.append(RegistryIssue("invalid_run_spend", "run spend must be non-negative ints"))
        elif (type(cap_calls) is int and calls > cap_calls) or (type(cap_evals) is int and evals > cap_evals):
            issues.append(RegistryIssue("run_over_budget", f"run {run.get('arm')}/{run.get('seed')} exceeds the cap"))
    labels = recompute_runner_evidence(report)
    issues.extend(RegistryIssue("evidence_label_downgraded", note) for note in labels["downgrades"])
    return ControlledComparisonCheck(
        report_kind=_runner.REPORT_KIND, equal_budget=bool(budget) and not any(
            i.code in ("unverified_arm", "run_over_budget", "invalid_run_spend") for i in issues),
        arms=tuple(executed), evidence_label=labels["evidence_label"],
        genuine_model_run=labels["genuine_model_run"],
        live_model_verified=labels["live_model_verified"], issues=tuple(issues))


def _check_comparison_report(report: Mapping[str, Any]) -> ControlledComparisonCheck:
    issues: list[RegistryIssue] = []
    accounting = report.get("budget_accounting") if isinstance(report.get("budget_accounting"), Mapping) else {}
    budget = report.get("budget") if isinstance(report.get("budget"), Mapping) else {}
    expected = budget.get("expected_llm_calls_per_arm")
    per_arm = accounting.get("per_arm") if isinstance(accounting.get("per_arm"), Mapping) else {}
    arms = tuple(m for m in _comparison.MODES if m in per_arm)
    if arms != _comparison.MODES:
        issues.append(RegistryIssue("missing_comparison_arm",
                                    f"report must cover {list(_comparison.MODES)}"))
    matched = accounting.get("matched") is True and type(expected) is int and all(
        isinstance(per_arm.get(name), Mapping) and per_arm[name].get("llm_calls") == expected
        and not per_arm[name].get("incomplete_seeds")
        for name in (*_comparison.MODES, *_comparison.CONTROLS))
    if not matched:
        issues.append(RegistryIssue("budget_not_matched", "arms and controls did not spend the declared budget"))
    if report.get("status") != "comparable":
        issues.append(RegistryIssue("not_comparable", f"report status is {report.get('status')!r}"))
    claimed_live = report.get("live_model_verified") is True
    if claimed_live:
        issues.append(RegistryIssue("evidence_label_downgraded",
                                    "the loss-only harness is offline only; live_model_verified lowered to false"))
    evidence = report.get("evidence_kind")
    return ControlledComparisonCheck(
        report_kind=_comparison.REPORT_KIND, equal_budget=matched, arms=arms,
        evidence_label=evidence if isinstance(evidence, str) else None,
        genuine_model_run=False, live_model_verified=False, issues=tuple(issues))


def recompute_runner_evidence(report: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute ``genuine_model_run`` / ``live_model_verified`` from the runs.

    The rules are the runner's: a run is genuine only when it is not a
    fixture, is not invalid and recorded at least one provider response; a
    report is live-verified only when it is not a fixture report and every
    completed run is genuine. A claimed label above the recomputed one is
    listed in ``downgrades``; nothing is ever upgraded.
    """
    runs = [r for r in report.get("runs", []) if isinstance(r, Mapping)] \
        if isinstance(report.get("runs"), list) else []
    genuine_runs = [run_is_genuine(r) for r in runs]
    fixture_flags = {r.get("offline_fixture") for r in runs}
    offline = fixture_flags != {False}
    completed = [g for r, g in zip(runs, genuine_runs) if r.get("status") == _runner.STATUS_COMPLETED]
    live = (not offline) and bool(completed) and all(completed)
    genuine = any(genuine_runs)
    if offline:
        label = _runner.EVIDENCE_OFFLINE_FIXTURE
    elif genuine:
        label = _runner.EVIDENCE_LIVE_RESPONSES
    else:
        label = _runner.EVIDENCE_NO_RESPONSE
    downgrades: list[str] = []
    if report.get("genuine_model_run") is True and not genuine:
        downgrades.append("genuine_model_run claimed but no run recorded a genuine provider response")
    if report.get("live_model_verified") is True and not live:
        downgrades.append("live_model_verified claimed but not every completed run is genuine")
    if report.get("evidence_label") not in (None, label):
        downgrades.append(f"evidence_label {report.get('evidence_label')!r} recomputed as {label!r}")
    return {"evidence_label": label, "genuine_model_run": genuine, "live_model_verified": live,
            "offline_fixture": offline, "downgrades": downgrades}


def run_is_genuine(run: Mapping[str, Any]) -> bool:
    responses = run.get("provider_responses")
    return (run.get("offline_fixture") is False and run.get("status") != _runner.STATUS_INVALID
            and type(responses) is int and responses > 0)


# --------------------------------------------------------------------------
# Module CLI (a ``libreevolve ablate`` hook is a follow-up after #254)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m libreevolve.problems.benchmarks.ablation_registry",
        description="AlphaEvolve Figure 8 ablation registry, results and exhibits (offline).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list registered variants")
    validate = sub.add_parser("validate", help="validate a registry file")
    validate.add_argument("path", type=Path, nargs="?", default=REGISTRY_PATH)
    check = sub.add_parser("check", help="check a saved report is an equal-budget controlled comparison")
    check.add_argument("report", type=Path)
    results = sub.add_parser("results", help="build an ablation results record from runner reports")
    results.add_argument("output", type=Path)
    results.add_argument("--source", nargs=3, action="append", required=True,
                         metavar=("TARGET_ID", "TARGET_FAMILY", "REPORT"),
                         help="one runner report and the target it covers (repeatable)")
    exhibits = sub.add_parser("exhibits", help="render Figure 8 exhibits from a results record")
    exhibits.add_argument("results", type=Path)
    exhibits.add_argument("output_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (OSError, ValueError) as exc:
        print(f"ablation registry refused: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "list":
        registry = load_registry()
        for variant in registry.variants:
            print(f"{variant.variant_id}\t{variant.runner_arm}\t{variant.execution}\t{variant.description}")
        return 0
    if args.command == "validate":
        validation = validate_registry(args.path)
        for issue in validation.issues:
            print(f"{issue.code}: {issue.message}" + (f" ({issue.variant_id})" if issue.variant_id else ""))
        print("ok" if validation.ok else "invalid")
        return 0 if validation.ok else 1
    if args.command == "check":
        result = validate_controlled_comparison(json.loads(args.report.read_text(encoding="utf-8")))
        print(json.dumps(result.to_json(), indent=2, sort_keys=True))
        return 0 if result.ok else 1
    if args.command == "results":
        from libreevolve.problems.benchmarks import ablation_results
        sources = [
            ablation_results.ResultSource(
                target_id=target_id, target_family=family,
                runner_report=json.loads(Path(path).read_text(encoding="utf-8")))
            for target_id, family, path in args.source
        ]
        record = ablation_results.build_ablation_results(sources)
        ablation_results.write_ablation_results(record, args.output)
        print(f"wrote {args.output} (evidence: {record['evidence']['evidence_label']}, "
              f"live_model_verified={str(record['evidence']['live_model_verified']).lower()})")
        return 0
    from libreevolve.problems.benchmarks import ablation_exhibits
    record = json.loads(args.results.read_text(encoding="utf-8"))
    manifest = ablation_exhibits.write_figure8_exhibits(record, args.output_dir)
    print(f"wrote {len(manifest['artifacts'])} exhibit artifacts to {args.output_dir} "
          f"(evidence: {manifest['evidence']['evidence_label']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
