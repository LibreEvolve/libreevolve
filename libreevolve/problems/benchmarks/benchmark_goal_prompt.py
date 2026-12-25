"""Benchmark goal-prompt records (#263, part 2).

Ported and narrowed from the experimental ``benchmark_goal_prompt`` module. A
goal prompt is the fixed task statement a benchmark run gives the model. The
record (``libreevolve.benchmark_goal_prompt.v1``) pins it so that a run can
cite exactly which prompt it used:

* the prompt text, its character count and a declared character limit;
* the bundled benchmark and the model lane it targets;
* a redaction policy that includes ``no_secrets`` and a claim boundary that
  says the prompt is ``not evidence`` of any result.

Validation refuses secret-like text. It reuses main's literal-credential
scanner (:func:`libreevolve.core.config_profiles.find_literal_credentials`)
and redaction rules (:func:`libreevolve.core.redaction.redact_sensitive_text`)
instead of a private pattern. With a
:class:`~libreevolve.problems.benchmarks.benchmark_run_contract.BenchmarkRunContract`
it also refuses a prompt that contains a held-out case: every stripped line,
and the whole prompt, is fingerprinted with
:func:`~libreevolve.problems.benchmarks.benchmark_hardening.heldout_fingerprint`.

The experimental checks against a CLI command line and a run-directory name
are not ported. Main's run contract identifies runs by digest instead; see
:func:`libreevolve.problems.benchmarks.benchmark_provider_profile.validate_run_declaration`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
from typing import Any

from libreevolve.core.config_profiles import find_literal_credentials
from libreevolve.core.redaction import redact_sensitive_text

from ._evidence import is_identifier, is_sha256, record_digest, sorted_issue_records
from .benchmark_hardening import heldout_fingerprint
from .benchmark_run_contract import BenchmarkRunContract

GOAL_PROMPT_SCHEMA = "libreevolve.benchmark_goal_prompt.v1"
MAX_CHARACTER_LIMIT = 200_000
GOAL_PROMPT_FIELDS = frozenset(
    {
        "schema",
        "prompt_id",
        "benchmark",
        "backend_type",
        "model",
        "prompt",
        "prompt_sha256",
        "prompt_character_count",
        "character_limit",
        "redaction_policy",
        "claim_boundary",
    }
)

GOAL_PROMPT_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "unknown_benchmark",
        "invalid_prompt",
        "invalid_character_limit",
        "prompt_exceeds_character_limit",
        "prompt_character_count_mismatch",
        "prompt_digest_mismatch",
        "secret_like_text",
        "invalid_redaction_policy",
        "claim_boundary_overclaim",
        "benchmark_mismatch",
        "heldout_leak",
    }
)


@dataclass(frozen=True)
class GoalPromptIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in GOAL_PROMPT_ISSUE_CODES:
            raise ValueError(f"unknown goal prompt issue code: {self.code}")


@dataclass(frozen=True)
class BenchmarkGoalPrompt:
    prompt_id: str
    benchmark: str
    backend_type: str
    model: str
    prompt: str
    character_limit: int
    redaction_policy: str
    claim_boundary: str

    @property
    def prompt_sha256(self) -> str:
        return prompt_sha256(self.prompt)

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": GOAL_PROMPT_SCHEMA,
            "prompt_id": self.prompt_id,
            "benchmark": self.benchmark,
            "backend_type": self.backend_type,
            "model": self.model,
            "prompt": self.prompt,
            "prompt_sha256": self.prompt_sha256,
            "prompt_character_count": len(self.prompt),
            "character_limit": self.character_limit,
            "redaction_policy": self.redaction_policy,
            "claim_boundary": self.claim_boundary,
        }

    @property
    def digest(self) -> str:
        return record_digest(self.to_record())


@dataclass(frozen=True)
class GoalPromptValidation:
    prompt: BenchmarkGoalPrompt | None
    issues: tuple[GoalPromptIssue, ...]

    @property
    def ok(self) -> bool:
        return self.prompt is not None and not self.issues

    def to_record(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "prompt_digest": None if self.prompt is None else self.prompt.digest,
            "issues": sorted_issue_records(list(self.issues)),
        }


def prompt_sha256(prompt: str) -> str:
    """SHA-256 of the prompt's UTF-8 bytes, with ``\\r\\n`` normalised to ``\\n``."""

    return hashlib.sha256(prompt.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _issue(code: str, subject: str, message: str) -> GoalPromptIssue:
    return GoalPromptIssue(code, subject, message)


def _known_benchmarks() -> frozenset[str]:
    from libreevolve.cli_benchmarks import benchmark_names

    return frozenset(benchmark_names())


def secret_like_fields(value: object) -> list[str]:
    """Field paths in ``value`` that hold or name something credential-like.

    Paths only, never values. Combines the config-profile credential scanner
    with the run-artifact redaction rules.
    """

    found = set(find_literal_credentials(value))

    def walk(item: object, path: str) -> None:
        if isinstance(item, str):
            if redact_sensitive_text(item) != item:
                found.add(path or "<root>")
        elif isinstance(item, Mapping):
            for key, child in item.items():
                walk(child, f"{path}.{key}" if path else str(key))
        elif isinstance(item, list):
            for index, child in enumerate(item):
                walk(child, f"{path}[{index}]")

    walk(value, "")
    return sorted(found)


def prompt_heldout_leaks(prompt: str, heldout_digests: tuple[str, ...] | frozenset[str]) -> int:
    """Count held-out fingerprints found in ``prompt`` (whole text or any line)."""

    targets = frozenset(heldout_digests)
    if not targets:
        return 0
    text = prompt.replace("\r\n", "\n")
    fingerprints = {heldout_fingerprint(text), heldout_fingerprint(text.strip())}
    fingerprints.update(heldout_fingerprint(line.strip()) for line in text.split("\n") if line.strip())
    return len(targets & fingerprints)


def validate_goal_prompt(
    record: object, *, contract: BenchmarkRunContract | None = None
) -> GoalPromptValidation:
    """Validate a ``libreevolve.benchmark_goal_prompt.v1`` record."""

    if not isinstance(record, Mapping):
        return GoalPromptValidation(None, (_issue("invalid_field", "prompt", "must be an object"),))
    issues: list[GoalPromptIssue] = []
    if record.get("schema") != GOAL_PROMPT_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {GOAL_PROMPT_SCHEMA}"))
    for key in sorted(str(item) for item in record if item not in GOAL_PROMPT_FIELDS):
        issues.append(_issue("invalid_field", key, "unknown goal prompt field"))
    for key in ("prompt_id", "backend_type"):
        if not is_identifier(record.get(key)):
            issues.append(_issue("invalid_field", key, "must be a safe identifier"))
    model = record.get("model")
    if not isinstance(model, str) or not model.strip() or len(model) > 128:
        issues.append(_issue("invalid_field", "model", "must be non-empty text (<= 128 chars)"))
    benchmark = record.get("benchmark")
    if benchmark not in _known_benchmarks():
        issues.append(_issue("unknown_benchmark", "benchmark", f"not a bundled benchmark: {benchmark!r}"))
    prompt = record.get("prompt")
    text = prompt if isinstance(prompt, str) else ""
    if not text.strip():
        issues.append(_issue("invalid_prompt", "prompt", "must be non-empty text"))
    limit = record.get("character_limit")
    if type(limit) is not int or not 0 < limit <= MAX_CHARACTER_LIMIT:
        issues.append(_issue("invalid_character_limit", "character_limit", f"an int in 1..{MAX_CHARACTER_LIMIT}"))
    elif len(text) > limit:
        issues.append(_issue("prompt_exceeds_character_limit", "prompt", f"{len(text)} > {limit}"))
    if record.get("prompt_character_count") != len(text):
        issues.append(_issue("prompt_character_count_mismatch", "prompt_character_count", "must equal len(prompt)"))
    digest = record.get("prompt_sha256")
    if not is_sha256(digest) or digest != prompt_sha256(text):
        issues.append(_issue("prompt_digest_mismatch", "prompt_sha256", "must be the sha256 of the prompt"))
    redaction = record.get("redaction_policy")
    if not isinstance(redaction, str) or "no_secrets" not in redaction:
        issues.append(_issue("invalid_redaction_policy", "redaction_policy", "must include no_secrets"))
    boundary = record.get("claim_boundary")
    if not isinstance(boundary, str) or "not evidence" not in boundary.lower():
        issues.append(_issue("claim_boundary_overclaim", "claim_boundary", "must say the prompt is not evidence"))
    for path in secret_like_fields(dict(record)):
        issues.append(_issue("secret_like_text", path, "secret-like text or credential field"))
    if contract is not None:
        if benchmark != contract.benchmark:
            issues.append(_issue("benchmark_mismatch", "benchmark", f"contract runs {contract.benchmark!r}"))
        leaks = prompt_heldout_leaks(text, contract.heldout_digests)
        if leaks:
            issues.append(_issue("heldout_leak", "prompt", f"contains {leaks} held-out case fingerprint(s)"))
    if issues:
        return GoalPromptValidation(None, tuple(issues))
    return GoalPromptValidation(
        BenchmarkGoalPrompt(
            prompt_id=record["prompt_id"],
            benchmark=benchmark,  # type: ignore[arg-type]
            backend_type=record["backend_type"],
            model=model,  # type: ignore[arg-type]
            prompt=text,
            character_limit=limit,  # type: ignore[arg-type]
            redaction_policy=redaction,  # type: ignore[arg-type]
            claim_boundary=boundary,  # type: ignore[arg-type]
        ),
        (),
    )


__all__ = [
    "BenchmarkGoalPrompt",
    "GOAL_PROMPT_ISSUE_CODES",
    "GOAL_PROMPT_SCHEMA",
    "GoalPromptIssue",
    "GoalPromptValidation",
    "MAX_CHARACTER_LIMIT",
    "prompt_heldout_leaks",
    "prompt_sha256",
    "secret_like_fields",
    "validate_goal_prompt",
]
