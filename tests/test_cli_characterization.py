"""Characterization of the CLI surface that #254 must keep (#628, #642, alpha).

Offline: only ``--help`` and option metadata are inspected, plus the shared
alpha/alpha_report code paths with a fake verifier. No provider is called.
"""

from __future__ import annotations

from pathlib import Path

import click
from click.testing import CliRunner
import pytest

import libreevolve.alpha_report as alpha_report
from libreevolve.cli import cli


def _command(*path: str) -> click.Command:
    command: click.Command = cli
    for name in path:
        assert isinstance(command, click.Group)
        command = command.commands[name]
    return command


def _options(command: click.Command) -> dict[str, click.Option]:
    found = {}
    for param in command.params:
        if isinstance(param, click.Option):
            for opt in (*param.opts, *param.secondary_opts):
                found[opt] = param
    return found


def _default(option: click.Option):
    """The effective default; click >= 8.3 reports an unset one as a sentinel."""
    default = option.default
    if type(default).__name__ == "Sentinel" or repr(default).endswith("UNSET"):
        return False if option.is_flag and not option.secondary_opts else None
    return default


# Flags each command shipped with before #254; names and defaults are frozen.
PRESERVED = {
    ("run",): {
        "--max-generations": None, "-g": None, "--max-evaluations": None,
        "--max-runtime-seconds": None, "--max-llm-calls": None,
        "--max-llm-provider-attempts": None, "--seed": None, "--run-name": None,
        "--progress": False, "--config": None, "--backend": None, "--api-key-env": None,
    },
    ("show",): {
        "--source-display-chars": 4096, "--full-source": False, "--redact-source": False,
    },
    ("doctor",): {"--offline": False, "--config": None, "--backend": None, "--api-key-env": None},
    ("init",): {"--problem": None},
    ("benchmark", "verify"): {
        "--candidate": None, "--primary-file": None, "--entrypoint": None,
        "--reference-bundle": None, "--timeout-sec": 60.0, "--json": False,
    },
    ("benchmark", "list"): {"--json": False},
    ("ablate",): {"--problem": None, "--output-dir": None, "--plan-only": False},
    ("alpha", "doctor"): {"--offline": False},
    ("alpha", "report"): {"--output": None},
    ("alpha", "export"): {"--source": "auto"},
}


@pytest.mark.parametrize("path", sorted(PRESERVED))
def test_preserved_flags_keep_their_names_and_defaults(path):
    options = _options(_command(*path))
    for flag, default in PRESERVED[path].items():
        assert flag in options, (path, flag)
        assert _default(options[flag]) == default, (path, flag)


def test_top_level_commands_are_a_superset_of_the_previous_surface():
    previous = {"init", "problems", "doctor", "resume", "benchmark", "ablate", "run",
                "show", "alpha"}
    assert previous <= set(cli.commands)
    assert {"export", "verify-export"} <= set(cli.commands)


def test_resume_accepts_the_same_config_flags_as_run():
    run_flags = set(_options(_command("run")))
    resume_flags = set(_options(_command("resume")))
    run_only = {"--overwrite", "--controller-checkpoint"}
    assert run_flags - run_only - resume_flags == set()


def test_help_text_uses_portable_invocations():
    for path in (("run",), ("resume",), ("show",), ("export",), ("verify-export",)):
        result = CliRunner().invoke(cli, [*path, "--help"])
        assert result.exit_code == 0, result.output
        assert "py -3.12" not in result.output


def test_module_entrypoint_uses_a_portable_program_name():
    source = (Path(alpha_report.__file__).parent / "__main__.py").read_text(encoding="utf-8")
    assert "python3 -m libreevolve" in source
    assert "py -3.12" not in source


# ------------------------------------------------- alpha / alpha_report paths


def test_read_exported_primary_is_confined_and_bounded(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "best_workspace").mkdir(parents=True)
    (run_dir / "best_workspace" / "seed.py").write_bytes(b"x=1\n")
    assert alpha_report.read_exported_primary(run_dir, "seed.py") == b"x=1\n"
    with pytest.raises(ValueError):
        alpha_report.read_exported_primary(run_dir, "../../outside.py")
    (run_dir / "best_workspace" / "big.py").write_bytes(
        b"#" * (alpha_report.MAX_SOURCE_BYTES + 1)
    )
    with pytest.raises(ValueError, match="exceeds"):
        alpha_report.read_exported_primary(run_dir, "big.py")


def test_report_and_export_verification_share_one_split_verifier(tmp_path, monkeypatch):
    calls: list[str] = []

    def fake_verify(raw, validator, entrypoint):
        calls.append(entrypoint)
        return {"status": "completed", "correctness": True, "score": 1.0}

    monkeypatch.setattr(alpha_report, "_verify", fake_verify)
    seen: list[bytes] = []
    original = alpha_report._verify_splits

    def spy(raw, validator):
        seen.append(raw)
        return original(raw, validator)

    monkeypatch.setattr(alpha_report, "_verify_splits", spy)
    verified = alpha_report.verify_candidate("x=1\n")
    assert verified["training"]["correctness"] is True
    run_dir = tmp_path / "run"
    (run_dir / "best_workspace").mkdir(parents=True)
    (run_dir / "best_workspace" / "seed.py").write_bytes(b"x=2\n")
    report = alpha_report.build_report(run_dir)
    assert report["best"]["path"] == "best_workspace/seed.py"
    # verify_candidate, then the report's baseline and its exported candidate.
    assert seen[0] == b"x=1\n" and seen[-1] == b"x=2\n" and len(seen) == 3
    assert calls == ["evaluate", "evaluate_holdout"] * 3
