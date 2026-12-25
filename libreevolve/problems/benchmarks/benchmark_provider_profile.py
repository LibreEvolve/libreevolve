"""Benchmark provider profiles and run declarations (#263, part 2).

Ported and narrowed from the experimental ``benchmark_provider_profile``
module. A provider profile (``libreevolve.benchmark_provider_profile.v1``)
says which model lane and budget a *live* benchmark run intends to use. It is
protocol input, never result evidence.

* The backend mapping is validated by main's own config validator
  (:meth:`libreevolve.core.config.Config.validate`), so a profile can only
  name a lane that a real run would accept. For Codex, that is the
  engineering-preview ``gpt-5.6-luna``/``high`` lane.
* Codex profiles must require local authentication and must not claim CI
  support.
* Raw transcripts are never committed by default, and the redaction policy
  includes ``no_secrets``.
* ``certification_status`` stays ``not_certified`` and ``claim_ready`` is
  always ``false``. Certification comes only from
  :mod:`~libreevolve.problems.benchmarks.result_certification`.
* Literal credentials and secret-like text are refused.

:func:`validate_run_declaration` replaces the experimental run-contract
auth, goal-prompt and command checks. It binds a run contract, a provider
profile and a goal prompt by digest and requires all three to agree. A live
lane must be declared as a ``live_model`` run, and the prompt must not
contain a held-out case.

Honesty boundary: a valid declaration says what a run *intends* to use. It
makes no provider call and is not evidence that a run happened. Subscription
charges may be unknown, so budgets are request counts and timeouts, never
dollar caps.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from libreevolve.core.config import Config, ConfigError

from ._evidence import is_identifier, is_sha256, record_digest, sorted_issue_records
from .benchmark_goal_prompt import BenchmarkGoalPrompt, prompt_heldout_leaks, secret_like_fields
from .benchmark_run_contract import BenchmarkRunContract

PROVIDER_PROFILE_SCHEMA = "libreevolve.benchmark_provider_profile.v1"
RUN_DECLARATION_SCHEMA = "libreevolve.benchmark_run_declaration.v1"
SUPPORT_STATUSES = (
    "experimental_protocol_input_not_benchmark_evidence",
    "supported_profile_without_certified_run_evidence",
    "local_only_profile",
)
BUDGET_FIELDS = ("max_generations", "proposals_per_generation", "timeout_sec")
MAX_BUDGET_VALUE = 1_000_000
PROFILE_FIELDS = frozenset(
    {
        "schema",
        "profile_id",
        "benchmark",
        "support_status",
        "backend",
        "supported_in_ci",
        "local_auth_required",
        "budget",
        "transcript_policy",
        "certification_status",
        "claim_ready",
        "run_contract_digest",
        "goal_prompt_digest",
        "claim_boundary",
    }
)

PROVIDER_PROFILE_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "unknown_benchmark",
        "invalid_support_status",
        "invalid_backend",
        "codex_ci_overclaim",
        "codex_auth_requirement_missing",
        "invalid_budget",
        "invalid_transcript_policy",
        "raw_transcript_commit_overclaim",
        "certification_status_overclaim",
        "claim_ready_overclaim",
        "claim_boundary_overclaim",
        "secret_like_text",
        "invalid_digest",
    }
)
RUN_DECLARATION_ISSUE_CODES = frozenset(
    {
        "benchmark_mismatch",
        "contract_digest_mismatch",
        "goal_prompt_digest_mismatch",
        "backend_mismatch",
        "model_mismatch",
        "evidence_tier_mismatch",
        "heldout_leak",
    }
)


@dataclass(frozen=True)
class ProviderProfileIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in PROVIDER_PROFILE_ISSUE_CODES | RUN_DECLARATION_ISSUE_CODES:
            raise ValueError(f"unknown provider profile issue code: {self.code}")


@dataclass(frozen=True)
class BenchmarkProviderProfile:
    profile_id: str
    benchmark: str
    support_status: str
    backend: Mapping[str, Any]
    supported_in_ci: bool
    local_auth_required: bool
    budget: tuple[tuple[str, int], ...]
    transcript_policy: Mapping[str, Any]
    run_contract_digest: str
    goal_prompt_digest: str
    claim_boundary: str

    @property
    def backend_type(self) -> str:
        return str(self.backend["type"])

    @property
    def model(self) -> str:
        return str(self.backend.get("model", ""))

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": PROVIDER_PROFILE_SCHEMA,
            "profile_id": self.profile_id,
            "benchmark": self.benchmark,
            "support_status": self.support_status,
            "backend": dict(self.backend),
            "supported_in_ci": self.supported_in_ci,
            "local_auth_required": self.local_auth_required,
            "budget": dict(self.budget),
            "transcript_policy": dict(self.transcript_policy),
            "certification_status": "not_certified",
            "claim_ready": False,
            "run_contract_digest": self.run_contract_digest,
            "goal_prompt_digest": self.goal_prompt_digest,
            "claim_boundary": self.claim_boundary,
        }

    @property
    def digest(self) -> str:
        return record_digest(self.to_record())


@dataclass(frozen=True)
class ProviderProfileValidation:
    profile: BenchmarkProviderProfile | None
    issues: tuple[ProviderProfileIssue, ...]

    @property
    def ok(self) -> bool:
        return self.profile is not None and not self.issues

    def to_record(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "profile_digest": None if self.profile is None else self.profile.digest,
            "issues": sorted_issue_records(list(self.issues)),
        }


def _issue(code: str, subject: str, message: str) -> ProviderProfileIssue:
    return ProviderProfileIssue(code, subject, message)


def _known_benchmarks() -> frozenset[str]:
    from libreevolve.cli_benchmarks import benchmark_names

    return frozenset(benchmark_names())


def _validate_backend(value: object, issues: list[ProviderProfileIssue]) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        issues.append(_issue("invalid_backend", "backend", "must be a backend mapping"))
        return None
    try:
        Config(backends=[dict(value)]).validate()
    except (ConfigError, TypeError, ValueError) as exc:
        issues.append(_issue("invalid_backend", "backend", f"rejected by config validation: {exc}"))
        return None
    return dict(value)


def _validate_budget(value: object, issues: list[ProviderProfileIssue]) -> tuple[tuple[str, int], ...]:
    if not isinstance(value, Mapping) or set(value) != set(BUDGET_FIELDS):
        issues.append(_issue("invalid_budget", "budget", f"exactly {list(BUDGET_FIELDS)}"))
        return ()
    pairs: list[tuple[str, int]] = []
    for key in BUDGET_FIELDS:
        item = value[key]
        if type(item) is not int or not 0 < item <= MAX_BUDGET_VALUE:
            issues.append(_issue("invalid_budget", f"budget.{key}", f"an int in 1..{MAX_BUDGET_VALUE}"))
        else:
            pairs.append((key, item))
    return tuple(pairs)


def _validate_transcripts(value: object, issues: list[ProviderProfileIssue]) -> Mapping[str, Any]:
    keys = {"raw_transcripts_committed", "redaction_policy", "retention_policy"}
    if not isinstance(value, Mapping) or set(value) != keys:
        issues.append(_issue("invalid_transcript_policy", "transcript_policy", f"exactly {sorted(keys)}"))
        return {}
    if value["raw_transcripts_committed"] is not False:
        issues.append(_issue("raw_transcript_commit_overclaim", "transcript_policy", "raw transcripts stay uncommitted"))
    redaction = value["redaction_policy"]
    if not isinstance(redaction, str) or "no_secrets" not in redaction:
        issues.append(_issue("invalid_transcript_policy", "transcript_policy.redaction_policy", "must include no_secrets"))
    if not isinstance(value["retention_policy"], str) or not value["retention_policy"].strip():
        issues.append(_issue("invalid_transcript_policy", "transcript_policy.retention_policy", "non-empty text"))
    return dict(value)


def validate_provider_profile(record: object) -> ProviderProfileValidation:
    """Validate a ``libreevolve.benchmark_provider_profile.v1`` record."""

    if not isinstance(record, Mapping):
        return ProviderProfileValidation(None, (_issue("invalid_field", "profile", "must be an object"),))
    issues: list[ProviderProfileIssue] = []
    if record.get("schema") != PROVIDER_PROFILE_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {PROVIDER_PROFILE_SCHEMA}"))
    for key in sorted(str(item) for item in record if item not in PROFILE_FIELDS):
        issues.append(_issue("invalid_field", key, "unknown profile field"))
    if not is_identifier(record.get("profile_id")):
        issues.append(_issue("invalid_field", "profile_id", "must be a safe identifier"))
    benchmark = record.get("benchmark")
    if benchmark not in _known_benchmarks():
        issues.append(_issue("unknown_benchmark", "benchmark", f"not a bundled benchmark: {benchmark!r}"))
    support = record.get("support_status")
    if support not in SUPPORT_STATUSES:
        issues.append(_issue("invalid_support_status", "support_status", f"one of {list(SUPPORT_STATUSES)}"))
    backend = _validate_backend(record.get("backend"), issues)
    ci, local_auth = record.get("supported_in_ci"), record.get("local_auth_required")
    if type(ci) is not bool or type(local_auth) is not bool:
        issues.append(_issue("invalid_field", "supported_in_ci", "supported_in_ci and local_auth_required are bools"))
    elif backend is not None and backend.get("type") == "codex":
        if ci:
            issues.append(_issue("codex_ci_overclaim", "supported_in_ci", "Codex OAuth lanes do not run in CI"))
        if not local_auth:
            issues.append(_issue("codex_auth_requirement_missing", "local_auth_required", "Codex needs local auth"))
    budget = _validate_budget(record.get("budget"), issues)
    transcripts = _validate_transcripts(record.get("transcript_policy"), issues)
    if record.get("certification_status") != "not_certified":
        issues.append(_issue("certification_status_overclaim", "certification_status", "must stay not_certified"))
    if record.get("claim_ready") is not False:
        issues.append(_issue("claim_ready_overclaim", "claim_ready", "provider profiles are never claim-ready"))
    for key in ("run_contract_digest", "goal_prompt_digest"):
        if not is_sha256(record.get(key)):
            issues.append(_issue("invalid_digest", key, "not a sha256 hex digest"))
    boundary = record.get("claim_boundary")
    if (
        not isinstance(boundary, str)
        or "not benchmark evidence" not in boundary.lower()
        or "does not certify" not in boundary.lower()
    ):
        issues.append(
            _issue("claim_boundary_overclaim", "claim_boundary", "must say: not benchmark evidence; does not certify")
        )
    for path in secret_like_fields(dict(record)):
        issues.append(_issue("secret_like_text", path, "secret-like text or credential field"))
    if issues or backend is None:
        return ProviderProfileValidation(None, tuple(issues))
    return ProviderProfileValidation(
        BenchmarkProviderProfile(
            profile_id=record["profile_id"],
            benchmark=benchmark,  # type: ignore[arg-type]
            support_status=support,  # type: ignore[arg-type]
            backend=backend,
            supported_in_ci=ci,  # type: ignore[arg-type]
            local_auth_required=local_auth,  # type: ignore[arg-type]
            budget=budget,
            transcript_policy=transcripts,
            run_contract_digest=record["run_contract_digest"],
            goal_prompt_digest=record["goal_prompt_digest"],
            claim_boundary=boundary,  # type: ignore[arg-type]
        ),
        (),
    )


@dataclass(frozen=True)
class RunDeclarationValidation:
    contract: BenchmarkRunContract
    profile: BenchmarkProviderProfile
    prompt: BenchmarkGoalPrompt
    issues: tuple[ProviderProfileIssue, ...]

    @property
    def ok(self) -> bool:
        return not self.issues

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": RUN_DECLARATION_SCHEMA,
            "ok": self.ok,
            "contract_digest": self.contract.digest,
            "profile_digest": self.profile.digest,
            "goal_prompt_digest": self.prompt.digest,
            "benchmark": self.contract.benchmark,
            "evidence_tier": self.contract.evidence_tier,
            "backend_type": self.profile.backend_type,
            "model": self.profile.model,
            "issues": sorted_issue_records(list(self.issues)),
            "boundary": "declaration_of_intent_not_run_evidence",
        }


def validate_run_declaration(
    contract: BenchmarkRunContract,
    profile: BenchmarkProviderProfile,
    prompt: BenchmarkGoalPrompt,
) -> RunDeclarationValidation:
    """Require a run contract, provider profile and goal prompt to agree."""

    issues: list[ProviderProfileIssue] = []
    if not contract.benchmark == profile.benchmark == prompt.benchmark:
        issues.append(
            _issue(
                "benchmark_mismatch",
                "benchmark",
                f"contract {contract.benchmark!r}, profile {profile.benchmark!r}, prompt {prompt.benchmark!r}",
            )
        )
    if profile.run_contract_digest != contract.digest:
        issues.append(_issue("contract_digest_mismatch", "run_contract_digest", "profile names another contract"))
    if profile.goal_prompt_digest != prompt.digest:
        issues.append(_issue("goal_prompt_digest_mismatch", "goal_prompt_digest", "profile names another prompt"))
    if prompt.backend_type != profile.backend_type:
        issues.append(_issue("backend_mismatch", "backend_type", f"{prompt.backend_type!r} != {profile.backend_type!r}"))
    if prompt.model != profile.model:
        issues.append(_issue("model_mismatch", "model", f"{prompt.model!r} != {profile.model!r}"))
    if contract.evidence_tier != "live_model":
        issues.append(
            _issue("evidence_tier_mismatch", "evidence_tier", "a provider-profile run must be declared live_model")
        )
    leaks = prompt_heldout_leaks(prompt.prompt, contract.heldout_digests)
    if leaks:
        issues.append(_issue("heldout_leak", "prompt", f"contains {leaks} held-out case fingerprint(s)"))
    return RunDeclarationValidation(contract, profile, prompt, tuple(issues))


__all__ = [
    "BUDGET_FIELDS",
    "BenchmarkProviderProfile",
    "PROVIDER_PROFILE_ISSUE_CODES",
    "PROVIDER_PROFILE_SCHEMA",
    "ProviderProfileIssue",
    "ProviderProfileValidation",
    "RUN_DECLARATION_ISSUE_CODES",
    "RUN_DECLARATION_SCHEMA",
    "RunDeclarationValidation",
    "SUPPORT_STATUSES",
    "validate_provider_profile",
    "validate_run_declaration",
]
