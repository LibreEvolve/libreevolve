"""Small onboarding surface for the local alpha workflow."""

from __future__ import annotations

from importlib.resources import files
import json
import os
from pathlib import Path
import shutil
import subprocess

import click
import yaml

from libreevolve.core.config import Config
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.cli_config_options import config_profile_options


_CODEX_CWD_NAME = ".codex-alpha-workspace"
_CODEX_LOGIN_STATUS_TIMEOUT_SECONDS = 5.0


def alpha_config(
    model: str,
    *,
    codex_cwd: str | None = None,
) -> dict:
    """Create a bounded engineering-preview config for subscription-backed Codex.

    Codex OAuth has no provider price or dollar-quota signal, so this config
    deliberately leaves token and cost budgets unset and bounds only local
    work (calls, evaluations, and wall-clock time).
    """
    if model != "gpt-5.6-luna":
        raise ValueError("The engineering preview supports the validated gpt-5.6-luna/high lane.")

    settings = {
        "max_generations": 3,
        "max_evaluations": 4,
        "max_runtime_seconds": 900,
        "eval_timeout_sec": 10,
        "max_llm_calls": 3,
        "max_llm_provider_attempts": 3,
        "llm_max_retries": 0,
        "llm_max_call_attempts": 1,
        "llm_fallback": False,
        # Codex owns the subprocess timeout; the run deadline can also cancel
        # the CLI process tree through the ensemble worker.
        "llm_call_timeout_sec": None,
        "mutation_mode": "full",
        "seed": 42,
    }

    settings.update(
        backends=[{
                "type": "codex", "model": model,
                "cwd": codex_cwd or _CODEX_CWD_NAME,
                "sandbox": "read-only",
                "timeout_sec": 180,
                "reasoning_effort": "high",
                "auth_name": "current",
                "ignore_user_config": True,
                "ignore_rules": True,
                "ephemeral": True,
                "output_json_field": "program",
                "disable_features": ["shell_tool"],
                "approval_policy": "never",
        }],
    )
    Config(**settings).validate()
    return settings


@click.group()
def alpha() -> None:
    """Set up and check a bounded local optimization experiment."""


@alpha.command("init")
@click.argument("destination", type=click.Path(path_type=Path))
@click.option("--model", type=click.Choice(["gpt-5.6-luna"]), default="gpt-5.6-luna",
              show_default=True, help="Validated engineering-preview model; reasoning is high.")
def initialize(
    destination: Path,
    model: str,
) -> None:
    """Create a bin-packing task in a new directory. Makes no provider calls."""
    try:
        if destination.exists() or destination.is_symlink():
            raise ValueError("Destination already exists. Choose a new directory.")
        codex_cwd = (
            str((destination / _CODEX_CWD_NAME).resolve())
        )
        settings = alpha_config(
            model,
            codex_cwd=codex_cwd,
        )
        source = files("libreevolve.problems.examples").joinpath("bin_packing")
        # Wheels are installed as ordinary directories; copy only task assets.
        shutil.copytree(Path(str(source)), destination,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        # Keep the Codex process rooted outside the evaluator/holdout directory.
        (destination / _CODEX_CWD_NAME).mkdir()
        (destination / "config.yaml").write_text(
            yaml.safe_dump(settings, sort_keys=False), encoding="utf-8"
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Created {destination}")
    click.echo("Use an existing Codex ChatGPT/OAuth login, then run:")
    click.echo(f'  libreevolve alpha doctor "{destination}"')
    click.echo(f'  libreevolve run "{destination}" --run-name first-experiment --progress')
    click.echo(
        "Codex uses subscription usage: token usage may be reported, but no "
        "per-token price, dollar cap, or hard token bound is configured. "
        "Call and runtime limits are local bounds; quota and charges remain unknown."
    )


@alpha.command("doctor")
@click.argument("problem_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--offline", is_flag=True, help="Skip credential/client checks; make no provider calls.")
@config_profile_options
def doctor(problem_dir: Path, offline: bool, config_profile: Path | None = None,
           backend: str | None = None, api_key_env: str | None = None) -> None:
    """Check task/configuration and local provider setup without generating candidates."""
    # Lazy import avoids coupling module registration to the CLI's helpers.
    from libreevolve.cli import (
        _build_config,
        _preflight_run_contracts, _mutation_llm_can_run,
    )
    from libreevolve.problems.loader import load_problem

    try:
        problem = load_problem(problem_dir)
        config = _build_config(
            problem, profile_path=config_profile, backend=backend, api_key_env=api_key_env,
        )
        # Config owns the backend rules (#612): registered provider types,
        # the Codex gpt-5.6-luna/high lane and loopback-only Ollama hosts.
        config.validate()
        backends = [dict(backend) for backend in config.backends]
        custom = [b for b in backends if b.get("type") not in _DOCTOR_PROVIDER_TYPES]
        if custom:
            raise ValueError(
                "alpha doctor checks registered providers only; a custom backend "
                "needs a caller-supplied allowlist that config cannot provide."
            )
        has_codex = any(b["type"] == "codex" for b in backends)
        limits = (
            "max_evaluations",
            "max_runtime_seconds",
            "max_llm_calls",
            "max_llm_provider_attempts",
        )
        if any(getattr(config, name) is None for name in limits):
            raise ValueError("Alpha runs require explicit evaluation, runtime, call and provider-attempt limits.")
        if has_codex and (
            config.max_llm_tokens is not None
            or config.max_llm_cost_microusd is not None
            or config.llm_role_token_limits
            or config.llm_role_cost_microusd_limits
            or any(
                b.get("cost_usd_per_million_tokens") is not None
                for b in backends
                if b["type"] == "codex"
            )
        ):
            raise ValueError(
                "Codex alpha runs do not support token or dollar caps; "
                "subscription usage and cost are not observable."
            )
        _preflight_run_contracts(problem, config)
        mutation_enabled = _mutation_llm_can_run(problem, config)
        setup_lines: list[str] = []
        if not offline and mutation_enabled:
            setup_lines = _local_provider_setup(backends)
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo("Task and evaluator contract: passed (local subprocess).")
    for backend in backends:
        click.echo(f"Provider: {backend['type']}; model: {backend['model']}")
    for name in limits:
        click.echo(f"{name}: {getattr(config, name)}")
    if offline:
        click.echo("Credential checks: skipped (offline)")
    elif not mutation_enabled:
        click.echo("Local provider setup: skipped (mutation disabled by configured limits)")
    else:
        for line in setup_lines:
            click.echo(line)
    if has_codex:
        click.echo(
            "Codex usage: subscription-backed; reported tokens are observational only, "
            "with no hard token bound or per-token price."
        )
        click.echo("Codex cost/quota: unknown; this configuration makes no dollar-cap claim.")
    if any(b["type"] in _API_KEY_ENV_VARS for b in backends):
        click.echo(
            "API provider cost/quota: unverified; doctor reads no account, price or "
            "quota and makes no dollar-cap claim."
        )
    if any(b["type"] == "ollama" for b in backends):
        click.echo(
            "Ollama server reachability and local model availability: not checked "
            "(doctor opens no connection)."
        )
    click.echo("Model access and billing remain unverified until a real request succeeds.")
    click.echo("Candidate execution inherits host access. Use a trusted local task.")


# Environment variables each API-key provider reads by default.  Only presence
# is checked; values are never printed, logged or returned.
_API_KEY_ENV_VARS: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),  # pragma: allowlist secret
    "anthropic": ("ANTHROPIC_API_KEY",),  # pragma: allowlist secret
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),  # pragma: allowlist secret
}
_DOCTOR_PROVIDER_TYPES = frozenset({"codex", "ollama", *_API_KEY_ENV_VARS})


def _api_key_env_names(backend: dict) -> tuple[str, ...]:
    """Return the environment variable names a backend reads its key from."""
    configured = backend.get("api_key_env")
    if isinstance(configured, str) and configured:
        return (configured,)
    return _API_KEY_ENV_VARS[backend["type"]]


def _env_var_present(name: str) -> bool:
    value = os.environ.get(name)
    return isinstance(value, str) and bool(value.strip())


def _local_provider_setup(backends: list[dict]) -> list[str]:
    """Run provider-appropriate local checks; never contacts a provider.

    Codex runs its bounded ``login status`` command once per distinct backend
    spec.  API-key providers check only that the key's environment variable
    is set.  Ollama re-applies config's syntactic loopback rule; no socket is
    opened and no name is resolved.  Every failure is collected so one run
    reports all of them.
    """
    from libreevolve.core.config import ConfigError, _validate_ollama_config_host

    lines: list[str] = []
    failures: list[str] = []
    codex_checked: list[dict] = []
    for index, backend in enumerate(backends):
        backend_type = backend["type"]
        if backend_type == "codex":
            if backend in codex_checked:
                continue
            codex_checked.append(backend)
            ok, status = _codex_login_status(backend)
            if not ok:
                failures.append(f"Codex local setup check failed: {status}")
                continue
            line = "Codex executable/login status: passed (local bounded check; no provider request)"
            if line not in lines:
                lines.append(line)
        elif backend_type in _API_KEY_ENV_VARS:
            names = _api_key_env_names(backend)
            label = " or ".join(names)
            if not any(_env_var_present(name) for name in names):
                failures.append(
                    f"{backend_type} local setup check failed: environment variable "
                    f"{label} is not set"
                )
                continue
            lines.append(
                f"{backend_type} API key environment variable {label}: present "
                "(value not printed; no provider request)"
            )
        elif backend_type == "ollama":
            try:
                _validate_ollama_config_host(f"backends[{index}]", backend)
            except ConfigError as exc:
                failures.append(f"ollama local setup check failed: {exc}")
                continue
            lines.append(
                f"ollama host {backend['host']}: loopback (syntactic check; "
                "no connection or name lookup)"
            )
    if failures:
        raise ValueError("; ".join(failures))
    return lines


def _codex_login_status(backend: dict | None = None) -> tuple[bool, str]:
    """Check local Codex OAuth status without invoking a model request.

    The status command owns any credential inspection. This helper only sees
    its exit status and bounded, generic diagnostics; it never opens auth
    files or prints command output. The selected auth home is resolved from
    the same backend fields used by the actual Codex adapter, and the child
    cannot fall back to an inherited OpenAI API key.
    """
    backend = backend or {"auth_name": "current"}
    try:
        from libreevolve.llm.codex_cli import _resolve_codex_command

        command = _resolve_codex_command()
    except (OSError, RuntimeError, ValueError):
        return False, "Codex executable was not found on PATH"
    try:
        from libreevolve.llm.codex_cli import _resolve_codex_auth

        auth = _resolve_codex_auth(
            codex_home=backend.get("codex_home"),
            auth_name=backend.get("auth_name"),
            auth_homes=backend.get("auth_homes"),
            auth_registry_path=backend.get("auth_registry_path"),
        )
    except (OSError, RuntimeError, ValueError):
        return False, "Codex auth selection could not be resolved"
    env = os.environ.copy()
    env.pop("OPENAI_API_KEY", None)
    if auth.home:
        env["CODEX_HOME"] = auth.home
    try:
        result = subprocess.run(
            [command, "login", "status"],
            capture_output=True,
            text=True,
            timeout=_CODEX_LOGIN_STATUS_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, (
            "Codex login status timed out after "
            f"{_CODEX_LOGIN_STATUS_TIMEOUT_SECONDS:g} seconds"
        )
    except (FileNotFoundError, OSError):
        return False, "Codex login status could not be started"
    if result.returncode != 0:
        return False, "Codex login status reported no usable local login"
    status_text = "\n".join(
        value for value in (result.stdout or "", result.stderr or "") if value
    )
    if "chatgpt" not in status_text.casefold():
        return False, "Codex login status did not report a ChatGPT OAuth login"
    return True, "Codex login status reported a local login"


def register_alpha(cli: click.Group) -> None:
    cli.add_command(alpha)


@alpha.group("share")
def share_group() -> None:
    """Review and render frozen public records; never execute code or upload."""


@share_group.command("inspect")
@click.argument("record_path", type=click.Path(path_type=Path))
def share_inspect(record_path: Path) -> None:
    """Validate and print the exact public payload and its approval digest."""
    from libreevolve.alpha_share_io import load_record
    from libreevolve.alpha_share_record import payload_sha256

    try:
        record = load_record(record_path)
        click.echo(json.dumps(record, indent=2, allow_nan=False))
        click.echo(f"Payload SHA-256: {payload_sha256(record)}")
        click.echo("Review every field, including hashes, before approving. No output was published.")
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc


@share_group.command("prepare")
@click.argument("run_dir", type=click.Path(path_type=Path))
@click.option("--public-id", required=True, help="Deliberately chosen public identifier, not a private run path.")
@click.option("--output", required=True, type=click.Path(path_type=Path), help="New local proposal JSON; not approved for publication.")
@click.option("--evidence", required=True, type=click.Path(path_type=Path), help="New PRIVATE preparation-evidence file.")
@click.option("--source", type=click.Choice(["auto", "history", "workspace"]), default="auto")
@click.option("--split", type=click.Choice(["training", "holdout"]), default="training")
@click.option("--allow-local-execution", is_flag=True, required=True, help="Acknowledge fresh candidate checks execute Python with host access.")
def share_prepare(run_dir: Path, public_id: str, output: Path, evidence: Path,
                  source: str, split: str, allow_local_execution: bool) -> None:
    """Freshly check a saved candidate and prepare an UNAPPROVED proposal.

    Executes candidate code locally. Makes no model request and uploads nothing.
    Keep both files local until reviewing the proposal and its exact digest.
    """
    from libreevolve.alpha_share_io import checked_path
    from libreevolve.alpha_share_prepare import prepare_run
    from libreevolve.alpha_share_record import canonical_bytes, payload_sha256

    if not allow_local_execution:
        raise click.ClickException("Explicit local-execution acknowledgement is required")
    try:
        proposal_path = checked_path(output, must_exist=False)
        evidence_path = checked_path(evidence, must_exist=False)
        if proposal_path == evidence_path or proposal_path.exists() or evidence_path.exists():
            raise ValueError("Choose distinct new proposal and private-evidence files")
        proposal, private = prepare_run(run_dir, public_result_id=public_id, source=source, split=split)
        for path, value in ((evidence_path, private), (proposal_path, proposal)):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(canonical_bytes(value) + b"\n")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Unapproved local proposal: {output}")
    click.echo(f"PRIVATE preparation evidence: {evidence}")
    click.echo(f"Payload SHA-256: {payload_sha256(proposal)}")
    click.echo("Review every public field and hash. No publication approval or upload occurred.")


@share_group.command("render")
@click.argument("record_path", type=click.Path(path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
@click.option("--approve-sha256", required=True, help="Affirm approval of this exact canonical public payload.")
@click.option("--approved-by", required=True, help="Operator name for the PRIVATE approval receipt, not public files.")
@click.option("--receipt", required=True, type=click.Path(path_type=Path), help="New PRIVATE receipt file outside the public destination.")
@click.option("--approve-source-link", is_flag=True, help="Separately approve the record's candidate source link.")
def share_render(record_path: Path, destination: Path, approve_sha256: str,
                 approved_by: str, receipt: Path, approve_source_link: bool) -> None:
    """Write a new static public bundle from a reviewed frozen JSON record.

    No candidate code runs, no remote resources are fetched, and nothing is
    uploaded. Keep the receipt private. Approval is not authentication.
    """
    from libreevolve.alpha_share_io import checked_path, export_public

    try:
        receipt_path = checked_path(receipt, must_exist=False)
        target = checked_path(destination, must_exist=False)
        if receipt_path.exists() or receipt_path == target or target in receipt_path.parents:
            raise ValueError("Choose a new private receipt file outside the public destination")
        approval = export_public(record_path, target, approved_sha256=approve_sha256,
                                 approved_by=approved_by, approve_source_link=approve_source_link)
        descriptor = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(approval, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Local public bundle: {destination}. Nothing uploaded.")
    click.echo(f"Private approval receipt: {receipt}. Do not publish this file.")


@alpha.command("report")
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--output", required=True, type=click.Path(path_type=Path),
              help="New HTML file for the report; existing files are never overwritten.")
def report_command(run_dir: Path, output: Path) -> None:
    """Reevaluate the exported bin-packing candidate and write a local report.

    Executes candidate Python in timed local subprocesses with host access.
    """
    from libreevolve.alpha_report import build_report, render_html

    if output.suffix.lower() != ".html":
        raise click.ClickException("Choose a new .html output file.")
    if output.exists() or output.is_symlink():
        raise click.ClickException("Report output already exists. Choose a new path.")
    try:
        report = build_report(run_dir)
        content = render_html(report)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(content)
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Report saved to {output}")
    click.echo("Review independent correctness, run status and usage before using the candidate.")


#: Receipt file name inside a ``--reference-verify`` export directory.
REFERENCE_RECEIPT_NAME = "export_verification_receipt.json"
_SHA256_HEX = frozenset("0123456789abcdef")


def _expected_reference_sha256(_ctx: click.Context, _param: click.Parameter,
                               value: str | None) -> str | None:
    """Accept a 64-digit hex reference pin digest; normalize it to lowercase."""
    if value is None:
        return None
    digest = value.strip().lower()
    if len(digest) != 64 or not set(digest) <= _SHA256_HEX:
        raise click.BadParameter("must be a 64-digit hexadecimal SHA-256 digest.")
    return digest


def _check_reference_options(reference_verify: bool, reference_bundle: Path | None,
                             reference_entrypoint: str | None,
                             expected_reference_sha256: str | None) -> None:
    """Refuse inconsistent reference flags as usage errors (exit 2), before any write."""
    if not reference_verify:
        given = [flag for flag, value in (
            ("--reference-bundle", reference_bundle),
            ("--reference-entrypoint", reference_entrypoint),
            ("--expected-reference-sha256", expected_reference_sha256),
        ) if value is not None]
        if given:
            raise click.UsageError(f"{', '.join(given)} requires --reference-verify.")
        return
    missing = [flag for flag, value in (
        ("--reference-bundle", reference_bundle),
        ("--reference-entrypoint", reference_entrypoint),
    ) if value is None]
    if missing:
        raise click.UsageError(f"--reference-verify requires {' and '.join(missing)}.")
    if not reference_entrypoint.isidentifier():
        raise click.BadParameter("must be a Python identifier.",
                                 param_hint="--reference-entrypoint")


def _reference_export(run_dir: Path, destination: Path, primary: str, code: bytes) -> dict:
    """Write the ``libreevolve export`` layout for the reviewed candidate.

    Calls :func:`libreevolve.export_verification.export_best_artifact`
    unchanged, so the run must be completed with a completed best-artifact
    export. The reference check covers ``best_workspace`` bytes, so the
    selected candidate must be exactly those bytes. Refusals exit 1 with the
    same ``export failed [<reason>]`` message as ``libreevolve export``.
    """
    from libreevolve.alpha_report import read_exported_primary
    from libreevolve.cli import _bounded_redacted_cli_text
    from libreevolve.export_verification import ExportError, export_best_artifact

    try:
        workspace_code = read_exported_primary(run_dir, primary)
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"export failed [best_workspace_unreadable]: {_bounded_redacted_cli_text(str(exc), 500)}"
        ) from exc
    if workspace_code != code:
        raise click.ClickException(
            "export failed [selected_candidate_not_best_workspace]: --reference-verify checks "
            "the run's best_workspace bytes; the selected candidate differs. Use --source "
            "workspace or omit --reference-verify."
        )
    try:
        return export_best_artifact(run_dir, destination).manifest
    except ExportError as exc:
        raise click.ClickException(
            f"export failed [{exc.reason}]: {_bounded_redacted_cli_text(str(exc), 500)}"
        ) from exc
    except OSError as exc:
        raise click.ClickException(
            f"export failed: {_bounded_redacted_cli_text(str(exc), 500)}"
        ) from exc


def _reference_verify(destination: Path, reference_bundle: Path, entrypoint: str,
                      expected_reference_sha256: str | None) -> dict:
    """Run ``libreevolve verify-export`` on ``destination`` and return the receipt.

    Invokes the ``verify-export`` command itself (a fresh ``python -I``
    process), so output and exit codes match it: a failed receipt exits 1
    and leaves the receipt for inspection; a timeout exits 1 with no receipt.
    The seed digest is checked against the bundled bin_packing problem.
    """
    from libreevolve.alpha_report import BUNDLED_PROBLEM
    from libreevolve.cli import verify_export_command

    receipt = destination / REFERENCE_RECEIPT_NAME
    click.get_current_context().invoke(
        verify_export_command, export_dir=destination, problem_dir=BUNDLED_PROBLEM,
        reference_root=reference_bundle, entrypoint=entrypoint, verifier="verify.py",
        expect_reference_digest=expected_reference_sha256, expect_seed_sha256=None,
        receipt=receipt, timeout_sec=900.0,
    )
    return json.loads(receipt.read_text(encoding="utf-8"))


@alpha.command("export")
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
@click.option("--source", type=click.Choice(["auto", "history", "workspace"]), default="auto",
              help="Require an explicit choice if the on-disk export differs from history.")
@click.option("--reference-verify", is_flag=True,
              help="Also write export_manifest.json and check it with the hash-pinned reference "
                   "verifier in a fresh process (as `libreevolve verify-export`). Completed runs only.")
@click.option("--reference-bundle", type=click.Path(exists=True, file_okay=False, path_type=Path),
              default=None, help="Trusted reference bundle holding verify.py and held-out fixtures.")
@click.option("--reference-entrypoint", default=None,
              help="Candidate function the reference verifier calls once per case.")
@click.option("--expected-reference-sha256", default=None, metavar="HEX",
              callback=_expected_reference_sha256,
              help="Fail closed unless the bundle's reference pin digest equals HEX.")
def export_command(run_dir: Path, destination: Path, source: str,
                   reference_verify: bool = False, reference_bundle: Path | None = None,
                   reference_entrypoint: str | None = None,
                   expected_reference_sha256: str | None = None) -> None:
    """Verify and export a single-file bin-packing candidate from saved history.

    Also supports inspectable cancelled runs. Executes candidate code locally.
    With --reference-verify the run must be completed, and the export also
    holds export_manifest.json, workspace/, run/ and an
    export_verification_receipt.v1 receipt; solution.py is written only when
    that receipt passed.
    """
    from libreevolve.alpha_report import read_exported_primary, verify_candidate
    from libreevolve.core.run_inspection import inspect_run

    _check_reference_options(reference_verify, reference_bundle, reference_entrypoint,
                             expected_reference_sha256)
    if destination.exists() or destination.is_symlink():
        raise click.ClickException("Export destination exists. Choose a new directory.")
    try:
        inspection = inspect_run(run_dir)
        if inspection.workspace is None:
            raise ValueError("Run has no recoverable candidate workspace.")
        primary, workspace = inspection.workspace
        if set(workspace) != {primary} or not primary.endswith(".py"):
            raise ValueError("Alpha export supports the single-file Python bin-packing task.")
        code = workspace[primary].encode("utf-8")
        source_kind = "history"
        exported = run_dir / "best_workspace" / primary
        if source == "workspace" or (source == "auto" and exported.exists()):
            try:
                exported_code = read_exported_primary(run_dir, primary)
            except ValueError as exc:
                if "exceeds" not in str(exc):
                    raise
                raise ValueError("Exported candidate exceeds the alpha size limit.") from exc
            if (source == "auto" and exported_code.replace(b"\r\n", b"\n")
                    != code.replace(b"\r\n", b"\n")):
                raise ValueError("The workspace differs from saved history. The report reviews "
                                 "workspace bytes. Choose --source workspace to export those bytes "
                                 "or --source history to export the recorded candidate.")
            code = exported_code
            source_kind = "workspace"
        verification = verify_candidate(code)
        if any(verification[split].get("status") != "completed"
               or verification[split].get("correctness") is not True
               for split in ("training", "holdout")):
            raise ValueError("Independent training/held-out verification did not pass; no export created.")
        if reference_verify:
            # Creates DESTINATION atomically; solution.py follows only a passed receipt.
            export_manifest = _reference_export(run_dir, destination, primary, code)
            reference_receipt = _reference_verify(destination, reference_bundle,
                                                  reference_entrypoint, expected_reference_sha256)
        else:
            destination.mkdir(parents=False)
        # Fixed export filename avoids applying historical path names to disk.
        (destination / "solution.py").write_bytes(code)
        history_match = code.replace(b"\r\n", b"\n") == workspace[primary].encode("utf-8").replace(b"\r\n", b"\n")
        verification.update(source_program_id=inspection.best.get("id") if history_match else None,
                            source_kind=source_kind, matches_history=history_match,
                            source_runtime_status=inspection.runtime_status,
                            exported_filename="solution.py")
        if reference_verify:
            verification["reference_verification"] = {
                "status": reference_receipt["status"],
                "receipt": REFERENCE_RECEIPT_NAME,
                "receipt_schema": reference_receipt["schema"],
                "export_manifest": "export_manifest.json",
                "export_manifest_schema": export_manifest["schema"],
                "pin_digest": (reference_receipt.get("reference") or {}).get("pin_digest"),
            }
        (destination / "verification.json").write_text(
            json.dumps(verification, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Verified export: {destination / 'solution.py'}")
    click.echo(f"Code SHA-256: {verification['code_sha256']}")
    click.echo(f"Source run: {inspection.runtime_status}")
    if reference_verify:
        click.echo(f"Export manifest: {destination / 'export_manifest.json'}")
        click.echo(f"Reference receipt: {destination / REFERENCE_RECEIPT_NAME} "
                   f"({reference_receipt['status']})")


@alpha.group("bundle")
def bundle_group() -> None:
    """Portable verified run evidence bundles (engineering preview)."""


@bundle_group.command("export")
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
def bundle_export_command(run_dir: Path, destination: Path) -> None:
    """Write a portable evidence bundle for a saved bin-packing run.

    Verifies the best candidate on training and held-out splits in fresh local
    subprocesses first (not a security sandbox). The bundle holds no
    validator, held-out cases, absolute host paths or credential-like text.
    """
    from libreevolve.alpha_report import EvidenceBundleError, export_evidence_bundle

    try:
        manifest = export_evidence_bundle(run_dir, destination)
    except EvidenceBundleError as exc:
        raise click.ClickException(
            f"bundle export failed [{exc.reason}]: {redact_sensitive_text(str(exc))[:500]}"
        ) from exc
    except OSError as exc:
        raise click.ClickException(f"bundle export failed: {redact_sensitive_text(str(exc))[:500]}") from exc
    click.echo(f"Evidence bundle: {destination}")
    click.echo(f"Files digest: {manifest['files_digest']}")
    click.echo(f"Claimed held-out score: {manifest['claimed_scores']['holdout']!r}")


@bundle_group.command("check")
@click.argument("bundle_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--receipt", type=click.Path(path_type=Path), default=None,
              help="New receipt JSON path outside the bundle; never overwritten.")
def bundle_check_command(bundle_dir: Path, receipt: Path | None) -> None:
    """Check a bundle offline and re-score it with the installed validator.

    Exits 1 when any file is tampered, added or missing, or when a fresh
    training or held-out score differs from a claim. Executes candidate code
    in local subprocesses (not a security sandbox).
    """
    from libreevolve.alpha_report import check_evidence_bundle

    if receipt is not None:
        if receipt.exists() or receipt.is_symlink():
            raise click.ClickException("Receipt path already exists. Choose a new path.")
        try:
            receipt.resolve().relative_to(bundle_dir.resolve())
        except ValueError:
            pass
        else:
            raise click.ClickException("Write the receipt outside the bundle directory.")
    result = check_evidence_bundle(bundle_dir)
    payload = json.dumps(result.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
    if receipt is not None:
        try:
            with receipt.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
        except OSError as exc:
            raise click.ClickException(redact_sensitive_text(str(exc))[:500]) from exc
    click.echo(f"Bundle check: {result.status}" + (f" [{result.reason.value}]" if result.reason else ""))
    if result.detail:
        click.echo(result.detail)
    if not result.passed:
        raise SystemExit(1)
