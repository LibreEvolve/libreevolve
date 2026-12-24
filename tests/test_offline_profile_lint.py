"""Offline tests for run profiles, typed config lint, manifest recording and the
legacy fictional profile check."""

from __future__ import annotations

import json
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase
from libreevolve.offline_profile_lint import (
    LINT_REPORT_SCHEMA,
    RUN_PROFILES,
    LintCode,
    LintFinding,
    LintSeverity,
    ProfileLintError,
    RunHost,
    enforce_run_profile,
    lint_config,
    main,
    resolve_run_profile,
    run_profile_manifest_record,
)

PROFILE = Path(__file__).parent / "fixtures/offline_profiles/local.json"


def run(path, digest):
    return subprocess.run([sys.executable, "-m", "libreevolve.offline_profile_lint", str(path), "--sha256", digest], capture_output=True, text=True)


class ProfileLintTest(unittest.TestCase):
    def test_entry_point_accepts_identified_profile(self):
        digest = hashlib.sha256(PROFILE.read_bytes()).hexdigest()
        result = run(PROFILE, digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(digest, result.stdout)

    def test_rejects_tampering_and_unsupported_settings(self):
        original = PROFILE.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_bytes(original + b" ")
            self.assertNotEqual(run(path, digest).returncode, 0)
            for content in (original.replace(b"fictional-local", b"distributed"), original.replace(b"no-execution", b"privileged"), b'{"format":"fictional-profile-v1","format":"fictional-profile-v1","host":"fictional-local","security":"no-execution"}'):
                path.write_bytes(content)
                self.assertNotEqual(run(path, hashlib.sha256(content).hexdigest()).returncode, 0)


_HARDENED_BACKEND = {
    "type": "codex",
    "model": "gpt-5.6-luna",
    "reasoning_effort": "high",
    "sandbox": "read-only",
    "approval_policy": "never",
}


def _hardened(**overrides) -> dict:
    settings = {
        "validator_network_policy": "deny",
        "max_evaluator_seconds": 60.0,
        "max_evaluator_subprocess_attempts": 8,
        "backends": [dict(_HARDENED_BACKEND)],
    }
    settings.update(overrides)
    return settings


def _codes(report) -> list[str]:
    return [finding.code.value for finding in report.findings]


def test_profiles_are_explicit_and_typed():
    assert sorted(RUN_PROFILES) == ["distributed-strict", "local-preview", "local-strict"]
    assert RUN_PROFILES["local-strict"].strict is True
    assert RUN_PROFILES["local-preview"].strict is False
    assert RUN_PROFILES["distributed-strict"].host is RunHost.DISTRIBUTED
    assert Config().run_profile is None
    with pytest.raises(ConfigError, match="run_profile must be one of"):
        Config(run_profile="cluster")
    with pytest.raises(ConfigError, match="run_profile must be one of"):
        resolve_run_profile(3)


def test_lint_codes_are_stable_and_unique():
    values = [code.value for code in LintCode]
    assert len(values) == len(set(values))
    assert LintCode.DISTRIBUTED_HOST_UNSUPPORTED.value == "PL001"
    assert LintCode.VALIDATOR_NETWORK_HOST.value == "PL101"
    assert LintCode.BACKEND_SANDBOX_FULL_ACCESS.value == "PL202"
    assert LintCode.CANDIDATE_METADATA_DESCRIPTOR_AXIS.value == "PL401"


def test_hardened_config_passes_strict_local_profile():
    config = Config(**_hardened(run_profile="local-strict"))
    report = enforce_run_profile(config)
    assert report is not None and report.passed
    assert report.findings == ()


def test_defaults_produce_deterministic_findings():
    report = lint_config(Config(), "local-strict")
    assert _codes(report) == ["PL101", "PL201", "PL301", "PL302"]
    assert all(isinstance(finding, LintFinding) for finding in report.findings)
    assert all(finding.severity is LintSeverity.WARNING for finding in report.findings)
    assert lint_config(Config(), "local-strict") == report


def test_strict_profile_fails_closed_on_any_finding():
    with pytest.raises(ProfileLintError) as excinfo:
        Config(run_profile="local-strict")
    assert isinstance(excinfo.value, ConfigError)
    assert [f.code.value for f in excinfo.value.report.blocking] == [
        "PL101", "PL201", "PL301", "PL302",
    ]
    assert "PL101 validator_network_policy" in str(excinfo.value)


def test_preview_profile_records_warnings_but_blocks_errors():
    config = Config(run_profile="local-preview")
    report = enforce_run_profile(config)
    assert report is not None and report.passed and report.findings
    with pytest.raises(ProfileLintError) as excinfo:
        Config(
            run_profile="local-preview",
            backends=[dict(_HARDENED_BACKEND, sandbox="danger-full-access")],
        )
    assert [f.code for f in excinfo.value.report.blocking] == [
        LintCode.BACKEND_SANDBOX_FULL_ACCESS
    ]


def test_distributed_profile_is_rejected_before_launch():
    with pytest.raises(ProfileLintError) as excinfo:
        Config(**_hardened(run_profile="distributed-strict"))
    blocking = excinfo.value.report.blocking
    assert [(f.code, f.severity, f.field) for f in blocking] == [
        (LintCode.DISTRIBUTED_HOST_UNSUPPORTED, LintSeverity.ERROR, "run_profile")
    ]


def test_unsafe_security_combinations_are_reported_in_order():
    config = Config(
        **_hardened(
            validator_network_policy="host",
            evaluator_artifact_redact_secrets=False,
            mutation_prompt_retention_mode="full",
            provider_response_retention_mode="full",
            validator_env_allowlist=["PATH", "EXAMPLE_API_TOKEN"],
            run_collision_policy="overwrite",
            llm_fallback=True,
            map_elites_descriptor_axes=[
                "performance",
                "candidate_metadata:style",
                "diversity",
            ],
            backends=[
                dict(
                    _HARDENED_BACKEND,
                    sandbox="danger-full-access",
                    approval_policy="on-request",
                ),
            ],
        )
    )
    report = lint_config(config, "local-preview")
    rows = [(f.severity.value, f.code.value, f.field) for f in report.findings]
    assert rows == [
        ("error", "PL202", "backends[0].sandbox"),
        ("warning", "PL101", "validator_network_policy"),
        ("warning", "PL102", "evaluator_artifact_redact_secrets"),
        ("warning", "PL103", "mutation_prompt_retention_mode"),
        ("warning", "PL103", "provider_response_retention_mode"),
        ("warning", "PL104", "validator_env_allowlist[1]"),
        ("warning", "PL105", "run_collision_policy"),
        ("warning", "PL203", "backends[0].approval_policy"),
        ("warning", "PL204", "llm_fallback"),
        ("warning", "PL401", "map_elites_descriptor_axes[1]"),
    ]
    assert not report.passed


def test_report_record_is_json_safe_and_stable():
    record = lint_config(Config(), "local-preview").to_record()
    assert record["schema"] == LINT_REPORT_SCHEMA
    assert record["status"] == "passed"
    assert record["enforcement"] == "error_findings"
    assert record["profile"]["name"] == "local-preview"
    assert record["findings"][0] == {
        "code": "PL101",
        "name": "validator_network_host",
        "severity": "warning",
        "field": "validator_network_policy",
        "message": (
            "validators inherit host network access; set 'deny' for "
            "socket-level denial"
        ),
    }
    assert json.loads(json.dumps(record, allow_nan=False)) == record
    assert run_profile_manifest_record(Config()) == {
        "schema": LINT_REPORT_SCHEMA,
        "profile": None,
        "status": "not_declared",
        "findings": [],
    }


def test_revalidation_reenforces_profile_after_mutation():
    config = Config(**_hardened(run_profile="local-strict"))
    config.validator_network_policy = "host"
    with pytest.raises(ProfileLintError):
        config.validate()


_OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}


def test_sandbox_not_read_only_is_a_warning():
    config = Config(**_hardened(backends=[dict(_HARDENED_BACKEND, sandbox="workspace-write")]))
    report = lint_config(config, "local-preview")
    assert [(f.code.value, f.severity.value) for f in report.findings] == [("PL201", "warning")]
    assert report.passed
    assert not lint_config(config, "local-strict").passed


def test_profile_is_recorded_in_run_manifest(tmp_path):
    config = Config(
        **_hardened(run_profile="local-strict", log_dir=str(tmp_path), problem_name="t")
    )
    ProgramDatabase(config, objective_schema=_OBJECTIVE_SCHEMA)
    manifests = list(Path(tmp_path).rglob("manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["config"]["run_profile"] == "local-strict"
    lint = manifest["policies"]["run_profile_lint"]
    assert lint["profile"]["name"] == "local-strict"
    assert lint["status"] == "passed"
    assert lint["findings"] == []


def test_undeclared_profile_is_recorded_as_not_declared(tmp_path):
    ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t"), objective_schema=_OBJECTIVE_SCHEMA
    )
    manifest = json.loads(
        next(Path(tmp_path).rglob("manifest.json")).read_text(encoding="utf-8")
    )
    assert manifest["config"]["run_profile"] is None
    assert manifest["policies"]["run_profile_lint"]["status"] == "not_declared"


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_cli_lints_config_file(tmp_path, capsys):
    path = _write_config(
        tmp_path,
        "validator_network_policy: deny\n"
        "max_evaluator_seconds: 60\n"
        "max_evaluator_subprocess_attempts: 8\n"
        "run_profile: distributed-strict\n"
        "backends:\n"
        "  - type: codex\n"
        "    model: gpt-5.6-luna\n"
        "    reasoning_effort: high\n"
        "    sandbox: read-only\n"
        "    approval_policy: never\n",
    )
    assert main(["--config", str(path), "--run-profile", "local-strict"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["status"] == "passed"
    assert main(["--config", str(path), "--run-profile", "distributed-strict"]) == 1
    record = json.loads(capsys.readouterr().out)
    assert [f["code"] for f in record["findings"]] == ["PL001"]


def test_cli_rejects_invalid_config_and_mixed_modes(tmp_path, capsys):
    path = _write_config(tmp_path, "validator_network_policy: open\n")
    assert main(["--config", str(path), "--run-profile", "local-preview"]) == 1
    assert "rejected:" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["--config", str(path)])
    with pytest.raises(SystemExit):
        main([])


def test_module_entry_point_runs_offline(tmp_path):
    path = _write_config(tmp_path, "{}\n")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "libreevolve.offline_profile_lint",
            "--config",
            str(path),
            "--run-profile",
            "local-strict",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["status"] == "rejected"
