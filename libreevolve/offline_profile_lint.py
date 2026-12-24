"""Pre-launch run-profile lint for LibreEvolve configs.

A run profile is an explicit, named deployment posture (``run_profile`` in
``config.yaml``). :func:`lint_config` inspects a validated
:class:`~libreevolve.core.config.Config` and returns typed findings with
stable codes in a deterministic order. :func:`enforce_run_profile` fails
closed before launch: a strict profile rejects any finding, the preview
profile rejects only ``error`` findings. Distributed hosts are declared so
that they can be rejected by name; this engineering preview runs locally only.

Lint is static. It never launches work, inspects a real host, or proves that
an operating-system sandbox exists. Local subprocess execution is not a
security sandbox.

The module also keeps the earlier inert ``fictional-profile-v1`` JSON check
(:func:`validate`) for its existing command-line contract.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from libreevolve.core.config import ConfigError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from libreevolve.core.config import Config

LINT_REPORT_SCHEMA = "libreevolve.run_profile_lint.v1"


class RunHost(str, Enum):
    LOCAL = "local"
    DISTRIBUTED = "distributed"


@dataclass(frozen=True)
class RunProfile:
    """A named deployment posture recorded in the run manifest."""

    name: str
    host: RunHost
    strict: bool
    description: str

    def to_record(self) -> dict[str, object]:
        return {
            "name": self.name,
            "host": self.host.value,
            "strict": self.strict,
            "description": self.description,
        }


RUN_PROFILES: dict[str, RunProfile] = {
    profile.name: profile
    for profile in (
        RunProfile(
            name="local-preview",
            host=RunHost.LOCAL,
            strict=False,
            description=(
                "Single-machine engineering preview; error findings block "
                "launch, warning findings are recorded."
            ),
        ),
        RunProfile(
            name="local-strict",
            host=RunHost.LOCAL,
            strict=True,
            description="Single-machine run that fails closed on any lint finding.",
        ),
        RunProfile(
            name="distributed-strict",
            host=RunHost.DISTRIBUTED,
            strict=True,
            description=(
                "Multi-host workers; declared so it is rejected before launch "
                "because distributed execution is unavailable in this preview."
            ),
        ),
    )
}


class LintSeverity(str, Enum):
    ERROR = "error"
    WARNING = "warning"


_SEVERITY_RANK = {LintSeverity.ERROR: 0, LintSeverity.WARNING: 1}


class LintCode(str, Enum):
    """Stable lint codes. Never renumber or reuse a retired code."""

    DISTRIBUTED_HOST_UNSUPPORTED = "PL001"
    VALIDATOR_NETWORK_HOST = "PL101"
    ARTIFACT_REDACTION_DISABLED = "PL102"
    FULL_RETENTION_MODE = "PL103"
    SENSITIVE_ENV_ALLOWLIST = "PL104"
    RUN_OVERWRITE_ENABLED = "PL105"
    BACKEND_SANDBOX_NOT_READ_ONLY = "PL201"
    BACKEND_SANDBOX_FULL_ACCESS = "PL202"
    BACKEND_APPROVAL_NOT_NEVER = "PL203"
    BACKEND_FALLBACK_ENABLED = "PL204"
    EVALUATOR_WALL_BUDGET_UNSET = "PL301"
    EVALUATOR_SUBPROCESS_BUDGET_UNSET = "PL302"
    CANDIDATE_METADATA_DESCRIPTOR_AXIS = "PL401"


@dataclass(frozen=True)
class LintFinding:
    code: LintCode
    severity: LintSeverity
    field: str
    message: str

    def sort_key(self) -> tuple[int, str, str]:
        return (_SEVERITY_RANK[self.severity], self.code.value, self.field)

    def to_record(self) -> dict[str, str]:
        return {
            "code": self.code.value,
            "name": self.code.name.lower(),
            "severity": self.severity.value,
            "field": self.field,
            "message": self.message,
        }


@dataclass(frozen=True)
class ProfileLintReport:
    profile: RunProfile
    findings: tuple[LintFinding, ...]

    @property
    def blocking(self) -> tuple[LintFinding, ...]:
        if self.profile.strict:
            return self.findings
        return tuple(
            finding for finding in self.findings if finding.severity is LintSeverity.ERROR
        )

    @property
    def passed(self) -> bool:
        return not self.blocking

    def to_record(self) -> dict[str, object]:
        return {
            "schema": LINT_REPORT_SCHEMA,
            "profile": self.profile.to_record(),
            "status": "passed" if self.passed else "rejected",
            "enforcement": "any_finding" if self.profile.strict else "error_findings",
            "findings": [finding.to_record() for finding in self.findings],
            "scope": "static_config_lint_not_host_or_sandbox_verification",
        }


class ProfileLintError(ConfigError):
    """Raised before launch when a run profile rejects the config."""

    def __init__(self, report: ProfileLintReport) -> None:
        self.report = report
        codes = ", ".join(
            f"{finding.code.value} {finding.field}" for finding in report.blocking
        )
        super().__init__(
            f"run_profile {report.profile.name!r} rejected the config: {codes}"
        )


def resolve_run_profile(name: object) -> RunProfile:
    if not isinstance(name, str) or name not in RUN_PROFILES:
        raise ConfigError(
            f"run_profile must be one of: {', '.join(sorted(RUN_PROFILES))}"
        )
    return RUN_PROFILES[name]


_RETENTION_FIELDS = (
    "mutation_prompt_retention_mode",
    "explicit_context_retention_mode",
    "quarantine_snapshot_retention_mode",
    "provider_response_retention_mode",
    "provider_error_retention_mode",
)
_SENSITIVE_ENV_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW(OR)?D|CREDENTIAL|AUTH|COOKIE|SESSION)", re.IGNORECASE
)
_FULL_ACCESS_SANDBOXES = frozenset({"danger-full-access"})


def lint_config(config: "Config", profile: RunProfile | str) -> ProfileLintReport:
    """Return deterministic, typed findings for ``config`` under ``profile``."""
    if not isinstance(profile, RunProfile):
        profile = resolve_run_profile(profile)
    findings: list[LintFinding] = []

    def add(code: LintCode, severity: LintSeverity, field: str, message: str) -> None:
        findings.append(LintFinding(code, severity, field, message))

    warn, error = LintSeverity.WARNING, LintSeverity.ERROR

    if profile.host is RunHost.DISTRIBUTED:
        add(
            LintCode.DISTRIBUTED_HOST_UNSUPPORTED,
            error,
            "run_profile",
            "distributed hosts are unavailable in this engineering preview",
        )
    if config.validator_network_policy == "host":
        add(
            LintCode.VALIDATOR_NETWORK_HOST,
            warn,
            "validator_network_policy",
            "validators inherit host network access; set 'deny' for socket-level denial",
        )
    if not config.evaluator_artifact_redact_secrets:
        add(
            LintCode.ARTIFACT_REDACTION_DISABLED,
            warn,
            "evaluator_artifact_redact_secrets",
            "evaluator artifacts are retained without secret redaction",
        )
    for name in _RETENTION_FIELDS:
        if getattr(config, name) == "full":
            add(
                LintCode.FULL_RETENTION_MODE,
                warn,
                name,
                "full retention stores unredacted text in run artifacts",
            )
    for index, env_name in enumerate(config.validator_env_allowlist):
        if _SENSITIVE_ENV_NAME.search(env_name):
            add(
                LintCode.SENSITIVE_ENV_ALLOWLIST,
                warn,
                f"validator_env_allowlist[{index}]",
                "allowlisted variable name looks credential-bearing",
            )
    if config.run_collision_policy == "overwrite":
        add(
            LintCode.RUN_OVERWRITE_ENABLED,
            warn,
            "run_collision_policy",
            "an existing run directory may be replaced",
        )
    for index, backend in enumerate(config.backends):
        label = f"backends[{index}]"
        sandbox = backend.get("sandbox")
        if sandbox in _FULL_ACCESS_SANDBOXES:
            add(
                LintCode.BACKEND_SANDBOX_FULL_ACCESS,
                error,
                f"{label}.sandbox",
                "full-access provider sandbox is unsupported",
            )
        elif sandbox != "read-only":
            add(
                LintCode.BACKEND_SANDBOX_NOT_READ_ONLY,
                warn,
                f"{label}.sandbox",
                "provider sandbox is not declared read-only",
            )
        approval = backend.get("approval_policy")
        if approval is not None and approval != "never":
            add(
                LintCode.BACKEND_APPROVAL_NOT_NEVER,
                warn,
                f"{label}.approval_policy",
                "unattended runs expect approval_policy 'never'",
            )
    if config.llm_fallback:
        add(
            LintCode.BACKEND_FALLBACK_ENABLED,
            warn,
            "llm_fallback",
            "provider fallback is enabled; failed calls are retried on another route",
        )
    if config.max_evaluator_seconds is None:
        add(
            LintCode.EVALUATOR_WALL_BUDGET_UNSET,
            warn,
            "max_evaluator_seconds",
            "no run-wide evaluator wall-clock cap is set",
        )
    if config.max_evaluator_subprocess_attempts is None:
        add(
            LintCode.EVALUATOR_SUBPROCESS_BUDGET_UNSET,
            warn,
            "max_evaluator_subprocess_attempts",
            "no run-wide evaluator subprocess cap is set",
        )
    for index, axis in enumerate(config.map_elites_descriptor_axes):
        if axis.startswith("candidate_metadata:"):
            add(
                LintCode.CANDIDATE_METADATA_DESCRIPTOR_AXIS,
                warn,
                f"map_elites_descriptor_axes[{index}]",
                "candidate-authored metadata can steer archive placement",
            )
    return ProfileLintReport(
        profile=profile,
        findings=tuple(sorted(findings, key=LintFinding.sort_key)),
    )


def enforce_run_profile(config: "Config") -> ProfileLintReport | None:
    """Lint ``config`` under its declared profile and fail closed if rejected."""
    if config.run_profile is None:
        return None
    report = lint_config(config, config.run_profile)
    if not report.passed:
        raise ProfileLintError(report)
    return report


def run_profile_manifest_record(config: "Config") -> dict[str, object]:
    """Manifest record of the declared profile and its lint findings."""
    if config.run_profile is None:
        return {
            "schema": LINT_REPORT_SCHEMA,
            "profile": None,
            "status": "not_declared",
            "findings": [],
        }
    return lint_config(config, config.run_profile).to_record()


# --- Legacy inert fictional-profile-v1 check ---------------------------------


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def validate(data: bytes, expected_sha256: str) -> str:
    """Check exact input identity and a deliberately small, inert JSON contract."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected SHA-256 must be 64 lowercase hexadecimal characters")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256:
        raise ValueError("input SHA-256 mismatch")
    try:
        profile = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid UTF-8 JSON") from exc
    if not isinstance(profile, dict) or set(profile) != {"format", "host", "security"}:
        raise ValueError("expected exactly format, host and security")
    if profile["format"] != "fictional-profile-v1":
        raise ValueError("unsupported format")
    if profile["host"] != "fictional-local":
        raise ValueError("unsupported host; distributed profiles are unavailable")
    if profile["security"] != "no-execution":
        raise ValueError("unsupported security setting")
    return digest


def _load_config_yaml(path: Path) -> "Config":
    from libreevolve.core.config import Config
    from libreevolve.core.yaml_utils import safe_load_unique

    loaded = safe_load_unique(path.read_text(encoding="utf-8"))
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict) or not all(isinstance(key, str) for key in loaded):
        raise ConfigError("config file must be a mapping with string keys")
    # Lint reports findings for the requested profile instead of letting
    # Config construction raise on the file's own declared profile.
    loaded.pop("run_profile", None)
    return Config(**loaded)


def _lint_config_file(path: Path, profile_name: str) -> int:
    import yaml

    try:
        profile = resolve_run_profile(profile_name)
        config = _load_config_yaml(path)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ConfigError, TypeError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 1
    report = lint_config(config, profile)
    print(json.dumps(report.to_record(), indent=2, sort_keys=True))
    return 0 if report.passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Lint a config.yaml under a run profile, or check a fictional profile."
    )
    parser.add_argument("profile", type=Path, nargs="?", help="fictional-profile-v1 JSON")
    parser.add_argument("--sha256", help="trusted SHA-256 of exact fictional input bytes")
    parser.add_argument("--config", type=Path, help="config.yaml to lint")
    parser.add_argument(
        "--run-profile",
        choices=sorted(RUN_PROFILES),
        help="profile to lint --config under (overrides run_profile in the file)",
    )
    args = parser.parse_args(argv)
    if args.config is not None:
        if args.profile is not None or args.sha256 is not None or args.run_profile is None:
            parser.error("--config requires --run-profile and no fictional profile")
        return _lint_config_file(args.config, args.run_profile)
    if args.profile is None or args.sha256 is None:
        parser.error("give a fictional profile with --sha256, or --config with --run-profile")
    try:
        digest = validate(args.profile.read_bytes(), args.sha256)
    except (OSError, ValueError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 1
    print(f"accepted fictional profile sha256:{digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
