from __future__ import annotations
import dataclasses, hashlib, json
from pathlib import Path
import click
from libreevolve.core.best_artifacts import writes_best_py
from libreevolve.cli_config_options import config_profile_options
from libreevolve.core.jsonl import StrictJsonlError, load_strict_json_object
from libreevolve.core.loop import evolve
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core import run_inspection as _run_inspection
from libreevolve.core.run_inspection import RunInspectionError
from libreevolve.core.yaml_utils import redacted_yaml_error

_SHOW_SOURCE_DISPLAY_LIMIT = 4096

# Compatibility source anchor for the README legacy-show boundary. Runtime
# status rendering remains owned by ``libreevolve.core.run_inspection``.
_LEGACY_HISTORY_ONLY_STATUS_SOURCE_ANCHOR = (
    "legacy history-only (manifest.json missing)"
)


@click.group()
def cli() -> None:
    """LibreEvolve engineering preview -- bounded local bin-packing optimization."""


from libreevolve.alpha import register_alpha

register_alpha(cli)


#: Exit status of a command this build does not offer yet (fails closed).
EXIT_FEATURE_UNAVAILABLE = 3
#: Exit status of ``benchmark verify`` when validity or quality did not pass.
EXIT_VERIFICATION_FAILED = 1
#: Exit status of ``resume`` when the checkpoint or config cannot be resumed.
#: The first stderr line is then a JSON diagnostic with a stable ``code``.
#: ``--restore-runtime-from-manifest`` refusals use it too, with a code that
#: starts with :data:`RUNTIME_RESTORE_REFUSAL_PREFIX` plus ``restore_kind``
#: (``incompatible`` or ``tampered``) and ``remedy`` fields.
EXIT_RESUME_REFUSED = 4
RUNTIME_RESTORE_REFUSAL_PREFIX = "runtime_restore."

#: ``--parent-selection-strategy`` values; each is one ``Config.validate`` accepts.
PARENT_SELECTION_STRATEGY_CHOICES = (
    "mixed", "exploit", "explore", "metric", "frontier", "lineage", "novelty",
    "recency", "visit_balanced",
)
#: ``--inspiration-strategy`` values; each is one ``Config.validate`` accepts.
INSPIRATION_STRATEGY_CHOICES = (
    "mixed", "random", "selection", "metric", "frontier", "lineage", "novelty",
    "recency", "metric_diverse",
)
#: ``--mutation-mode`` values; each is one ``Config.validate`` accepts.
MUTATION_MODE_CHOICES = ("diff", "full", "adaptive")

#: CLI option name -> ``Config`` field for the plain value overrides. An
#: omitted option leaves the field as config.yaml / the profile set it.
#: There is deliberately no token or dollar-cap flag: engineering-preview
#: configs refuse ``max_llm_tokens`` / ``max_llm_cost_microusd`` because
#: subscription charges are unknown.
_RUN_CONFIG_OVERRIDE_FIELDS = (
    "max_generations", "max_evaluations", "max_evaluator_seconds",
    "max_runtime_seconds", "proposals_per_generation", "max_llm_calls",
    "max_llm_provider_attempts", "max_llm_seconds", "llm_max_retries", "llm_max_call_attempts", "llm_fallback",
    "llm_max_response_chars", "llm_call_history_max", "llm_call_timeout_sec",
    "prompt_max_chars", "prompt_max_estimated_tokens", "explore_ratio",
    "parent_selection_strategy", "inspiration_strategy", "mutation_mode", "seed",
)


def run_config_options(func):
    """Options that shape a run's ``Config``, shared by ``run`` and ``resume``.

    ``resume`` must rebuild the source run's config exactly (its fingerprint
    is checked), so both commands take the same flags. Values arrive as the
    names in :data:`_RUN_CONFIG_OVERRIDE_FIELDS` plus ``plugins``,
    ``backends``, ``config_profile``, ``backend`` and ``api_key_env``.
    """

    options = [
        click.option("--max-generations", "-g", type=int, default=None),
        click.option("--max-evaluations", type=int, default=None,
                     help="Maximum number of seed/candidate evaluations."),
        click.option("--max-evaluator-seconds", type=float, default=None,
                     help="Maximum cumulative evaluator elapsed seconds."),
        click.option("--max-runtime-seconds", type=float, default=None,
                     help="Maximum local run duration."),
        click.option("--proposals-per-generation", type=int, default=None,
                     help="Mutation proposals evaluated in each generation."),
        click.option("--max-llm-calls", type=int, default=None),
        click.option("--max-llm-provider-attempts", type=int, default=None),
        click.option("--max-llm-seconds", type=float, default=None,
                     help="Maximum cumulative LLM call latency in seconds."),
        click.option("--llm-max-retries", type=int, default=None,
                     help="Retries on the same backend before fallback or failure."),
        click.option("--llm-max-call-attempts", type=int, default=None,
                     help="Maximum original/retry/fallback attempts per LLM call."),
        click.option("--llm-fallback/--no-llm-fallback", default=None,
                     help="Enable or disable fallback to another configured backend."),
        click.option("--llm-max-response-chars", type=int, default=None,
                     help="Maximum accepted LLM response characters."),
        click.option("--llm-call-history-max", type=int, default=None,
                     help="Maximum retained in-memory LLM call records."),
        click.option("--llm-call-timeout-sec", type=float, default=None,
                     help="Per-call timeout in seconds for each LLM backend call."),
        click.option("--prompt-max-chars", type=int, default=None,
                     help="Maximum rendered prompt characters before deterministic truncation."),
        click.option("--prompt-max-estimated-tokens", type=int, default=None,
                     help="Maximum estimated prompt tokens before deterministic truncation."),
        click.option("--explore-ratio", "-e", type=float, default=None,
                     help="Probability of exploring (random parent) instead of exploiting."),
        click.option("--parent-selection-strategy",
                     type=click.Choice(PARENT_SELECTION_STRATEGY_CHOICES), default=None,
                     help="Parent sampling policy."),
        click.option("--inspiration-strategy",
                     type=click.Choice(INSPIRATION_STRATEGY_CHOICES), default=None,
                     help="Inspiration sampling policy."),
        click.option("--mutation-mode", type=click.Choice(MUTATION_MODE_CHOICES), default=None,
                     help="SEARCH/REPLACE diffs, full replacement, or adaptive per candidate."),
        click.option("--seed", type=int, default=None),
        click.option("--plugins", "-p", "plugins", multiple=True, metavar="NAME",
                     help="Built-in plugin to enable (repeatable); see the plugin registry."),
        click.option("--backends", "-b", "backends", multiple=True, metavar="TYPE[:MODEL]",
                     help="Replace the configured backends with this ordered list "
                          "(repeatable). Not combinable with --backend or --api-key-env."),
    ]
    for option in reversed(options):
        func = option(func)
    return config_profile_options(func)


@dataclasses.dataclass
class _PreparedRun:
    """A validated problem and config, before any run-directory write.

    ``resume --restore-runtime-from-manifest`` (#305) validates the source run
    between :func:`_prepare_run` and :func:`_execute_evolve`.
    """

    problem: object
    config: object
    plugin_specs: list[str]

    @property
    def run_dir(self) -> Path:
        return Path(self.config.log_dir) / self.config.problem_name


def _prepare_run(problem_dir, options: dict, *, run_name, overwrite: bool = False) -> _PreparedRun:
    """Load the problem and build and validate its config; writes nothing.

    Raises ``ConfigError``/``OSError``/``ValueError``/``click.ClickException``.
    """

    from libreevolve.plugins.registry import validate_plugin_specs
    from libreevolve.problems.loader import load_problem

    backends = tuple(options.get("backends") or ())
    if backends and options.get("backend") is not None:
        raise click.UsageError("--backends cannot be combined with --backend")
    if backends and options.get("api_key_env") is not None:
        raise click.UsageError(
            "--backends cannot be combined with --api-key-env; declare "
            "api_key_env per backend in a --config profile"
        )
    problem = load_problem(problem_dir)
    if not problem.initial_programs:
        raise click.ClickException("No seed programs found.")
    config = _build_config(
        problem,
        **{name: options.get(name) for name in _RUN_CONFIG_OVERRIDE_FIELDS},
        profile_path=options.get("config_profile"),
        backend=options.get("backend"),
        api_key_env=options.get("api_key_env"),
        backends=backends,
    )
    if run_name:
        config.problem_name = run_name
    if overwrite:
        config.run_collision_policy = "overwrite"
    config.validate()
    plugin_specs = list(options.get("plugins") or ())
    if "entry_point" in plugin_specs:
        raise click.UsageError(
            "--plugins takes built-in plugin names; an entry_point plugin needs "
            "options and cannot be selected by name"
        )
    validate_plugin_specs(plugin_specs)
    _preflight_run_contracts(problem, config)
    return _PreparedRun(problem=problem, config=config, plugin_specs=plugin_specs)


def _load_cli_plugins(prepared: _PreparedRun):
    if not prepared.plugin_specs:
        return None
    from libreevolve.plugins.registry import load_plugins

    return load_plugins(prepared.plugin_specs, run_dir=prepared.run_dir)


def _execute_evolve(prepared: _PreparedRun, *, progress: bool, **evolve_kwargs):
    """Run ``evolve`` with cancellation, failure and export handling shared by
    ``run`` and ``resume``. Returns the best program."""

    from libreevolve.alpha_progress import observe_progress
    from libreevolve.core.best_artifacts import (
        BestArtifactExportError,
        require_completed_best_artifact_export,
    )

    run_dir = prepared.run_dir
    try:
        with observe_progress(run_dir, progress):
            # Pass only non-default options, so a plain run calls
            # evolve(problem, config) exactly as before #254.
            best = evolve(prepared.problem, prepared.config, **{
                key: value for key, value in evolve_kwargs.items()
                if value is not None and value is not False
            })
    except KeyboardInterrupt:
        click.echo(f"Cancelled. Inspect saved state in {run_dir}; "
                   "the latest work may be incomplete.", err=True)
        raise click.exceptions.Exit(130)
    except Exception as exc:
        message = redact_sensitive_text(str(exc))[:1000]
        raise click.ClickException(
            f"Run failed: {message}. Inspect saved state in {run_dir}."
        ) from exc
    if best is None:
        raise click.ClickException("Evolution produced no valid programs.")
    click.echo(f"\nBest fitness: {best.fitness:.6f}")
    try:
        require_completed_best_artifact_export(run_dir)
    except BestArtifactExportError as exc:
        raise click.ClickException(str(exc)) from exc
    best_workspace = run_dir / "best_workspace"
    primary_file = getattr(best, "primary_file", "main.py")
    if writes_best_py(primary_file):
        click.echo(f"Best program saved to: {run_dir / 'best.py'}")
    else:
        # Non-Python entrypoints are saved under their own filename only.
        click.echo(
            f"Best program saved to: {best_workspace.joinpath(*primary_file.split('/'))}"
        )
    click.echo(f"Best workspace saved to: {best_workspace}")
    return best


def _announce_run(config, run_dir: Path) -> None:
    click.echo(f"Running {config.max_generations} generations on '{config.problem_name}'...")
    click.echo(f"Run artifacts: {run_dir}. Press Ctrl+C to cancel.")
    from libreevolve.core.config import soft_evaluator_work_limit_notice

    limit_notice = soft_evaluator_work_limit_notice(config)
    if limit_notice:
        click.echo(limit_notice)


@cli.command("init")
@click.argument("destination", type=click.Path(path_type=Path))
@click.option(
    "--problem", "problem_name", required=True,
    help="Bundled problem to scaffold; see `libreevolve problems`.",
)
def init_command(destination: Path, problem_name: str) -> None:
    """Scaffold a bundled problem into a new directory, with an offline preflight.

    Makes no provider calls. A problem without its own config.yaml gets the
    bounded engineering-preview Codex lane (gpt-5.6-luna/high) and explicit
    evaluation, runtime and call limits.
    """
    import yaml
    from libreevolve import cli_benchmarks as _bench
    from libreevolve.alpha import _CODEX_CWD_NAME, alpha_config

    try:
        wrote_config = not _bench.problem_ships_config(problem_name)
        config_yaml = None
        extra_dirs: tuple[str, ...] = ()
        if wrote_config:
            settings = alpha_config(
                "gpt-5.6-luna", codex_cwd=str((destination / _CODEX_CWD_NAME).resolve())
            )
            config_yaml = yaml.safe_dump(settings, sort_keys=False)
            extra_dirs = (_CODEX_CWD_NAME,)
        report = _bench.scaffold_problem(
            problem_name, destination, config_yaml=config_yaml, extra_dirs=extra_dirs
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    click.echo(f"Created {destination} from bundled problem '{problem_name}'.")
    click.echo(
        "Offline preflight: passed "
        f"({report.seed_count} seed(s), {report.evaluator_contracts} evaluator "
        "contract(s); no provider call)."
    )
    click.echo(f"Backends: {', '.join(report.backends)}")
    if wrote_config:
        click.echo("config.yaml: written (bounded engineering-preview Codex lane).")
    else:
        click.echo("config.yaml: kept from the bundled problem.")
    click.echo("Next:")
    click.echo(f'  libreevolve doctor "{destination}"')
    click.echo(f'  libreevolve run "{destination}" --run-name first-experiment --progress')
    click.echo("Candidate execution inherits host access. Use a trusted local task.")


@cli.command("problems")
def problems_command() -> None:
    """List bundled problems `libreevolve init --problem` can scaffold."""
    from libreevolve import cli_benchmarks as _bench

    for name in _bench.registered_problems():
        click.echo(name)


@cli.command("inspect-prompt")
@click.argument("problem_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--config", "config_profile", type=click.Path(dir_okay=False, path_type=Path),
              metavar="PROFILE", help="YAML profile layered over the task's config.yaml.")
@click.option("--generation", type=click.IntRange(0, 0), default=0, show_default=True,
              help="Only generation zero (the first unevaluated seed) is available.")
@click.option("--json", "as_json", is_flag=True, help="Emit a versioned JSON summary.")
def inspect_prompt_command(problem_dir: Path, config_profile: Path | None,
                           generation: int, as_json: bool) -> None:
    """Measure the seed prompt offline without printing its contents.

    No evaluation, plugins, run directory or model backend are needed.
    """
    from libreevolve.core.prompt_guards import PromptLeakError
    from libreevolve.core.prompt_inspection import inspect_assembled_prompt
    from libreevolve.problems.loader import load_problem

    # Reuse run's config layering, but skip evaluator and backend preflights.
    # Input errors can contain private paths, YAML values or template text.
    try:
        problem = load_problem(problem_dir)
        config = _build_config(problem, profile_path=config_profile)
        config.validate()
        report = inspect_assembled_prompt(problem, config)
    except PromptLeakError:
        raise click.ClickException("Holdout guard blocked the seed prompt.") from None
    except (OSError, TypeError, ValueError, OverflowError):
        raise click.ClickException(
            "Cannot inspect the seed prompt. Check the problem, seeds and configuration."
        ) from None

    if as_json:
        summary = {"schema": "libreevolve.cli_inspect_prompt.v1", "generation": generation, **report}
        click.echo(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
        return

    click.echo(f"Generation {generation} (unevaluated seed) | Holdout guard: {report['holdout_guard']}")
    click.echo("Packed sections before the final cap (provider counts unavailable offline):")
    for name, section in report["sections"].items():
        click.echo(
            f"  {name}: {section['chars']} chars, {section['estimated_tokens']} estimated tokens"
            f" (occurrences: {section['occurrences']}, rendered chars: {section['rendered_estimate_chars']})"
        )
    click.echo(f"Packing: {report['packing']['status']}")
    for decision in report["packing"]["decisions"]:
        click.echo(f"  {decision['name']}: {decision['action']} "
                   f"({decision['original_chars']} -> {decision['replacement_chars']} chars)")
    for name, status in report["final_truncated_sections"].items():
        click.echo(f"Final cap: {name}: {status}")
    click.echo(f"Final prompt: {report['prompt_chars']} chars, {report['estimated_tokens']} estimated tokens; "
               f"truncated: {report['final_truncated']}")


@cli.command("doctor")
@click.argument("problem_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--offline", is_flag=True, help="Skip credential/client checks; make no provider calls.")
@config_profile_options
@click.pass_context
def doctor_command(ctx: click.Context, problem_dir: Path, offline: bool,
                   config_profile=None, backend=None, api_key_env=None) -> None:
    """Check a task's configuration, backends and evaluator without generating candidates.

    Runs the same checks as `libreevolve alpha doctor` (shared logic, not a
    second implementation). With --offline no provider or credential check runs.
    """
    from libreevolve.alpha import doctor as alpha_doctor

    ctx.invoke(alpha_doctor, problem_dir=problem_dir, offline=offline,
               config_profile=config_profile, backend=backend, api_key_env=api_key_env)


@cli.command("resume")
@click.argument("run_dir", type=click.Path(path_type=Path))
@click.option("--problem", "problem_dir", required=True,
              type=click.Path(exists=True, file_okay=False),
              help="The source run's problem directory.")
@click.option("--run-name", required=True,
              help="New output directory name under the config's log_dir; never the source run.")
@run_config_options
@click.option("--restore-runtime-from-manifest", "restore_runtime", is_flag=True,
              help="Before restoring anything, check the source manifest against this "
                   "problem and config (problem hash, metric schema, backend count, seed, "
                   "budget limits), verify its archive replay, and carry its recorded "
                   "consumption and wall clock into the resumed budget.")
@click.option("--progress", is_flag=True, help="Print evaluated candidate counts, generations, and scores.")
def resume_command(run_dir: Path, problem_dir, run_name: str, progress: bool = False,
                   restore_runtime: bool = False, **options) -> None:
    """Continue an interrupted run from its controller checkpoint in a new run directory.

    RUN_DIR must have been started with `run --controller-checkpoint`. Pass the
    same problem and config flags as the source run: a changed config, seed or
    evaluator is refused (fingerprint_mismatch). A refusal exits 4 with a JSON
    diagnostic on the first stderr line and writes nothing. The source run is
    only read. This is a state-continuation resume, not a trace replay.

    With --restore-runtime-from-manifest, a source run whose problem, metric
    schema, backend count, seed or budget limits differ, or whose manifest,
    checkpoint, history or archive evidence fails its checks, is refused the
    same way with a ``runtime_restore.*`` code, before the checkpoint is
    restored.
    """
    from libreevolve.core.config import ConfigError
    from libreevolve.core.controller_checkpoint import ControllerCheckpointError
    from libreevolve.core.evolve_resume import EvolveResumeError, load_evolve_resume_bundle

    try:
        prepared = _prepare_run(problem_dir, options, run_name=run_name)
    except (ConfigError, OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    new_run_dir = prepared.run_dir
    if new_run_dir.resolve(strict=False) == Path(run_dir).resolve(strict=False):
        _refuse_resume("resume_same_run_dir",
                       "a resumed run must write to a new run directory, not its source")
    restore_plan = None
    if restore_runtime:
        restore_plan = _plan_runtime_restore_or_refuse(run_dir, prepared)
    try:
        bundle = load_evolve_resume_bundle(run_dir)
    except (ControllerCheckpointError, EvolveResumeError) as exc:
        _refuse_resume(exc.code, str(exc))
    try:
        _preflight_llm_backends_if_needed(prepared.problem, prepared.config)
        _prepare_run_dir_for_cli(prepared.config)
        plugins = _load_cli_plugins(prepared)
    except (ConfigError, OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    created = not new_run_dir.exists()
    click.echo(
        f"Resuming '{Path(run_dir).name}' after {bundle.generations_completed} "
        f"completed generation(s) into '{prepared.config.problem_name}'."
    )
    if restore_plan is not None:
        click.echo(
            "Runtime restore validated: archive replay "
            f"{restore_plan.archive_replay.get('status')}, budget from "
            f"{', '.join(restore_plan.budget.sources)}."
        )
    _announce_run(prepared.config, new_run_dir)
    try:
        _execute_evolve(prepared, progress=progress, plugins=plugins,
                        controller_checkpoint=True, resume_from=bundle,
                        runtime_restore=restore_plan)
    except click.ClickException as exc:
        from libreevolve.core.runtime_restore import RuntimeRestoreError

        cause = exc.__cause__
        if isinstance(cause, RuntimeRestoreError):
            if created:
                _remove_empty_dir(new_run_dir)
            _refuse_runtime_restore(cause)
        if isinstance(cause, (EvolveResumeError, ControllerCheckpointError)):
            if created:
                _remove_empty_dir(new_run_dir)
            _refuse_resume(cause.code, str(cause))
        raise


def _plan_runtime_restore_or_refuse(run_dir: Path, prepared: _PreparedRun):
    """Validate the source run for --restore-runtime-from-manifest; writes nothing."""
    from libreevolve.core.runtime_restore import RuntimeRestoreError, plan_runtime_restore

    try:
        return plan_runtime_restore(
            run_dir,
            prepared.config,
            objective_schema=prepared.problem.objective_schema(),
            problem_dir=prepared.problem.problem_dir,
        )
    except RuntimeRestoreError as exc:
        _refuse_runtime_restore(exc)


def _refuse_runtime_restore(exc) -> None:
    _refuse_resume(
        RUNTIME_RESTORE_REFUSAL_PREFIX + exc.code,
        exc.message,
        extra={"restore_kind": exc.kind, "remedy": exc.remedy},
    )


def _refuse_resume(code: str, message: str, *, extra: dict | None = None) -> None:
    text = _bounded_redacted_cli_text(message, 500)
    record = {"kind": "resume_refused", "code": code, "message": text}
    if extra:
        record.update(extra)
    click.echo(json.dumps(record, sort_keys=True), err=True)
    click.echo(f"Error: resume refused [{code}]: {text}", err=True)
    raise click.exceptions.Exit(EXIT_RESUME_REFUSED)


def _remove_empty_dir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


@cli.group("benchmark")
def benchmark_group() -> None:
    """List and verify bundled benchmarks with the independent reference verifier."""


@benchmark_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
def benchmark_list(as_json: bool) -> None:
    """List bundled benchmarks that have a reference verifier."""
    from libreevolve import cli_benchmarks as _bench

    specs = [spec.to_dict() for spec in _bench.BENCHMARKS]
    if as_json:
        click.echo(json.dumps(specs, indent=2, sort_keys=True))
        return
    for spec in specs:
        rule = spec["quality_threshold"]["rule"]
        click.echo(
            f"{spec['name']}: entrypoint={spec['entrypoint']} - {spec['description']} "
            f"Acceptance: valid and {rule}."
        )


@benchmark_group.command("verify")
@click.argument("name")
@click.option(
    "--candidate", type=click.Path(exists=True, path_type=Path), default=None,
    help="Candidate file or directory; defaults to the bundled seed.",
)
@click.option("--primary-file", default=None, help="Entry file of a candidate directory.")
@click.option("--entrypoint", default=None, help="Override the benchmark's entrypoint function.")
@click.option(
    "--reference-bundle", type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None, help="Use this trusted bundle (with verify.py) instead of the bundled verifier.",
)
@click.option(
    "--timeout-sec", type=click.FloatRange(min=0, min_open=True), default=60.0,
    show_default=True, help="Per-process timeout for the verifier and the candidate.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the full v2 verification record.")
def benchmark_verify(name, candidate, primary_file, entrypoint, reference_bundle,
                     timeout_sec, as_json) -> None:
    """Score a candidate with a hash-pinned reference verifier and print its receipt.

    Acceptance needs validity (completed, valid, execution-bound) and quality
    (the benchmark's declared score threshold), checked independently; exits
    non-zero unless both pass. A verifier that returns no cases is refused
    (reference_cases_empty).
    """
    from libreevolve import cli_benchmarks as _bench

    try:
        spec = _bench.get_benchmark(name)
        if candidate is None:
            workspace = _bench.seed_workspace(spec)
            forbidden: tuple[Path, ...] = ()
            label = "bundled seed"
        else:
            workspace = _bench.candidate_workspace(candidate, primary_file)
            root = candidate if candidate.is_dir() else candidate.parent
            forbidden = (root,)
            label = str(candidate)
        result = _bench.verify_benchmark(
            spec, workspace, reference_bundle=reference_bundle, entrypoint=entrypoint,
            forbidden_roots=forbidden, timeout_sec=timeout_sec,
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    verdict = _bench.BenchmarkVerdict(spec, result)
    if as_json:
        click.echo(json.dumps(verdict.to_dict(), indent=2, sort_keys=True, allow_nan=False))
    else:
        click.echo(f"Benchmark:      {spec.name} (candidate: {label})")
        click.echo(f"Status:         {result.status}")
        if result.reason is not None:
            click.echo(f"Reason:         {result.reason}")
        if result.detail:
            click.echo(f"Detail:         {_bounded_redacted_cli_text(result.detail, 500)}")
        click.echo(f"Cases:          {result.case_count}")
        click.echo(
            f"Validity:       {'passed' if verdict.validity_passed else 'failed'} "
            f"(is_valid={result.is_valid}, execution-bound={result.execution_bound})"
        )
        click.echo(
            f"Quality:        {'passed' if verdict.quality_passed else 'failed'} "
            f"(score={result.score}; requires {spec.threshold_text}: {spec.quality_rule})"
        )
        click.echo(f"Accepted:       {verdict.accepted}")
        click.echo(f"Receipt digest: {result.receipt_digest}")
        click.echo("Boundary: local host subprocesses; not a security sandbox.")
    if not verdict.accepted:
        raise click.exceptions.Exit(EXIT_VERIFICATION_FAILED)


@cli.command("ablate")
@click.argument("spec", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--problem", "problem_dir", required=True,
              type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--output-dir", required=True, type=click.Path(path_type=Path))
@click.option("--plan-only", is_flag=True,
              help="Validate the spec, arms, providers and budgets; run nothing.")
def ablate_command(spec: Path, problem_dir: Path, output_dir: Path, plan_only: bool) -> None:
    """Run the equal-budget ablation runner (#304); a thin wrapper over
    `libreevolve.tools.ablation_runner`.

    Without --plan-only this runs every arm and seed through the configured
    backends, which makes provider calls. Non-loopback providers are refused
    unless the spec sets allow_non_local_providers.
    """
    from libreevolve.tools import ablation_runner

    argv = [str(spec), "--problem", str(problem_dir), "--output-dir", str(output_dir)]
    if plan_only:
        argv.append("--plan-only")
    status = ablation_runner.main(argv)
    if status != 0:
        raise click.exceptions.Exit(status)


@cli.command()
@click.argument("problem_dir", type=click.Path(exists=True, file_okay=False))
@run_config_options
@click.option("--run-name", type=str, default=None, help="New output directory name under runs/.")
@click.option("--overwrite", is_flag=True,
              help="Replace existing run artifacts in the target run directory.")
@click.option("--controller-checkpoint", is_flag=True,
              help="Write a generation-boundary controller checkpoint so "
                   "`libreevolve resume` can continue this run.")
@click.option("--progress", is_flag=True, help="Print evaluated candidate counts, generations, and scores.")
def run(problem_dir, run_name=None, overwrite=False, controller_checkpoint=False,
        progress=False, **options):
    """Run bounded optimization on a problem directory.

    Flags override the task's config.yaml and any --config profile; an
    omitted flag leaves the configured value. The validated lane is
    Codex OAuth gpt-5.6-luna/high (engineering preview).
    """
    from libreevolve.core.config import ConfigError
    from libreevolve.plugins.registry import PluginRegistryError

    try:
        prepared = _prepare_run(problem_dir, options, run_name=run_name, overwrite=overwrite)
        _preflight_llm_backends_if_needed(prepared.problem, prepared.config)
        _prepare_run_dir_for_cli(prepared.config)
        plugins = _load_cli_plugins(prepared)
    except (ConfigError, PluginRegistryError, OSError, ValueError) as exc:
        raise click.ClickException(redact_sensitive_text(str(exc))) from exc
    _announce_run(prepared.config, prepared.run_dir)
    _execute_evolve(prepared, progress=progress, plugins=plugins,
                    controller_checkpoint=controller_checkpoint, resume_from=None)


@cli.command()
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--source-display-chars",
    type=click.IntRange(1, 1_000_000),
    default=_SHOW_SOURCE_DISPLAY_LIMIT,
    show_default=True,
    help="Maximum characters to print per source body before truncation.",
)
@click.option(
    "--full-source",
    is_flag=True,
    help="Print complete selected source bodies instead of truncating them.",
)
@click.option(
    "--redact-source",
    is_flag=True,
    help="Redact secret-like source text before printing or truncating it.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print a machine-readable summary; source bodies only with --full-source.",
)
@click.option("--metric-archive", metavar="NAME", help="List saved cell elites and normalized values for one metric.")
@click.option("--failures", is_flag=True, help="Show all failure history count buckets, not just the top five.")
@click.option("--lineage", metavar="ID", help="Follow saved primary parents from the root to this program.")
def show(
    run_dir: str, source_display_chars: int, full_source: bool, redact_source: bool,
    as_json: bool = False, metric_archive: str | None = None, failures: bool = False,
    lineage: str | None = None,
) -> None:
    """Inspect a previous run."""
    run_path = Path(run_dir)
    try:
        inspection = _run_inspection.inspect_run(
            run_path, metric_archive=metric_archive, lineage=lineage, allow_no_best=failures
        )
    except RunInspectionError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        summary = _show_json_summary(
            run_path, inspection, full_source=full_source, redact=redact_source
        )
        if inspection.metric_elites is not None:
            summary["metric_archive"] = {
                "metric": metric_archive,
                "placement_verified": False,
                "elites": [dataclasses.asdict(row) for row in inspection.metric_elites],
            }
        if inspection.ancestor_chain is not None:
            summary["lineage"] = inspection.ancestor_chain
        if failures:
            counts = inspection.failure_counts
            summary["failures"] = dataclasses.asdict(counts) if counts is not None else None
        click.echo(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
        return
    best = inspection.best
    click.echo(f"Total programs: {inspection.total}")
    click.echo(f"Run status:     {inspection.runtime_status}")
    if best is None:
        click.echo("Selection:      none (no archive-retained valid programs)")
    else:
        click.echo(f"Selection:      {inspection.selection}")
        click.echo(f"Best fitness:   {best['fitness']:.6f} (generation {best['generation']})")
    for summary in (
        inspection.archive_summary,
        inspection.lineage_summary,
        inspection.prompt_summary,
        inspection.evaluation_summary,
        inspection.feedback_summary,
        None if failures else inspection.failure_summary,
        inspection.validator_boundary_summary,
        inspection.run_artifact_bundle_summary,
        inspection.quarantine_summary,
        inspection.non_jsonl_artifact_summary,
    ):
        if summary:
            click.echo(summary)
    if inspection.metrics:
        click.echo(
            "Metrics:        "
            f"{json.dumps(inspection.metrics, sort_keys=True, allow_nan=False)}"
        )
    if inspection.metric_elites is not None:
        click.echo(f"Metric archive: {metric_archive} ({len(inspection.metric_elites)} cells; placement unverified)")
        for elite in inspection.metric_elites:
            click.echo(
                f"  island={elite.island_id} cell={elite.cell} program={elite.program_id} "
                f"normalized={elite.normalized_value}"
            )
    if inspection.ancestor_chain is not None:
        click.echo("Parent chain:   " + " -> ".join(inspection.ancestor_chain))
    if failures:
        counts = inspection.failure_counts
        if counts is None:
            click.echo("Failures:      unavailable (failure_history.jsonl missing)")
        else:
            click.echo(f"Failures:      total={counts.total}; repeated_records={counts.repeated_records}")
            for name, buckets in (("reason", counts.admission_reasons), ("error", counts.errors)):
                for label, count in sorted(buckets.items(), key=lambda item: (-item[1], item[0])):
                    click.echo(f"  {name}={json.dumps(label)} count={count}")
    if best is None:
        return
    if inspection.workspace is None:
        click.echo("\n--- Best program ---\n")
        click.echo(
            _show_source_text(
                best["code"],
                display_limit=None if full_source else source_display_chars,
                redact=redact_source,
            )
        )
    else:
        primary_file, files = inspection.workspace
        paths = [primary_file] + [
            path for path in sorted(files) if path != primary_file
        ]
        click.echo("\n--- Best workspace ---\n")
        click.echo(f"Primary file:   {primary_file}")
        click.echo(f"Files:          {', '.join(paths)}")
        for path in paths:
            suffix = " (primary)" if path == primary_file else ""
            click.echo(f"\n--- {path}{suffix} ---\n")
            click.echo(
                _show_source_text(
                    files[path],
                    path=path,
                    display_limit=None if full_source else source_display_chars,
                    redact=redact_source,
                )
            )


#: Machine-readable ``show --json`` summary schema (CLI output, not a run artifact).
SHOW_JSON_SCHEMA = "libreevolve.cli_show.v1"


def _show_json_summary(
    run_path: Path, inspection: _run_inspection.InspectionResult, *, full_source: bool, redact: bool
) -> dict:
    best = inspection.best
    workspace = None
    sources: dict[str, str] | None = None
    if inspection.workspace is None:
        if full_source and best is not None:
            sources = {"program": best["code"]}
    else:
        primary_file, files = inspection.workspace
        workspace = {
            "primary_file": primary_file,
            "files": [primary_file] + [p for p in sorted(files) if p != primary_file],
        }
        if full_source:
            sources = {path: files[path] for path in workspace["files"]}
    if sources is not None and redact:
        sources = {path: redact_sensitive_text(text) for path, text in sources.items()}
    export = _load_best_artifact_export_record(run_path)
    return {
        "schema": SHOW_JSON_SCHEMA,
        "total_programs": inspection.total,
        "run_status": inspection.runtime_status,
        "selection": inspection.selection,
        "best": (
            {key: best.get(key) for key in ("id", "fitness", "generation", "parent_id")}
            if best is not None else None
        ),
        "metrics": inspection.metrics or {},
        "workspace": workspace,
        "best_artifact_export": {"status": export.get("status")} if export else None,
        "source": sources,
    }


@cli.command("export")
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
def export_command(run_dir: Path, destination: Path) -> None:
    """Export a completed run's best workspace with a verified-export manifest.

    Copies best_workspace plus the run's manifest.json and history.jsonl into
    the new DESTINATION and records their SHA-256 digests, lineage and claimed
    score. Check the export with `libreevolve verify-export` (a fresh process).
    Refusals exit 1 with a typed reason. Runs no candidate code.
    """
    from libreevolve.export_verification import ExportError, export_best_artifact

    try:
        result = export_best_artifact(run_dir, destination)
    except ExportError as exc:
        raise click.ClickException(
            f"export failed [{exc.reason}]: {_bounded_redacted_cli_text(str(exc), 500)}"
        ) from exc
    except OSError as exc:
        raise click.ClickException(
            f"export failed: {_bounded_redacted_cli_text(str(exc), 500)}"
        ) from exc
    click.echo(f"Export: {result.destination}")
    click.echo(f"Best program: {result.manifest['best_program_id']}")
    click.echo(f"Workspace SHA-256: {result.manifest['workspace_sha256']}")


#: Runs ``export_verification.main`` from the same package in a fresh isolated
#: interpreter: ``-I`` drops PYTHON* variables, user site and the cwd from
#: ``sys.path``; the package root is the first argument.
_VERIFY_EXPORT_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from libreevolve.export_verification import main; "
    "raise SystemExit(main(sys.argv[1:]))"
)


@cli.command("verify-export")
@click.option("--export", "export_dir", required=True,
              type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--problem", "problem_dir", required=True,
              type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--reference", "reference_root", required=True,
              type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="Trusted reference bundle holding the verifier.")
@click.option("--entrypoint", required=True, help="Verifier entrypoint function.")
@click.option("--verifier", default="verify.py", show_default=True)
@click.option("--expect-reference-digest", default=None)
@click.option("--expect-seed-sha256", default=None)
@click.option("--receipt", required=True, type=click.Path(path_type=Path),
              help="New receipt JSON path; an existing file is never overwritten.")
@click.option("--timeout-sec", type=click.FloatRange(min=0, min_open=True), default=900.0,
              show_default=True, help="Timeout for the whole verifier process.")
def verify_export_command(export_dir, problem_dir, reference_root, entrypoint, verifier,
                          expect_reference_digest, expect_seed_sha256, receipt,
                          timeout_sec) -> None:
    """Independently verify an export in a fresh isolated Python process.

    Wraps `python -I -m libreevolve.export_verification verify`: it reads only
    the export, the problem directory and the reference bundle, recomputes
    every digest and the lineage, and rescores the workspace with the
    hash-pinned reference verifier. Exits 0 when the receipt passed, 1 when it
    failed, 2 when the receipt path exists. Candidate code runs in local host
    subprocesses, which are not a security sandbox.
    """
    import subprocess
    import sys

    import libreevolve

    if receipt.exists() or receipt.is_symlink():
        click.echo("Error: receipt path already exists. Choose a new path.", err=True)
        raise click.exceptions.Exit(2)
    package_root = str(Path(libreevolve.__file__).resolve().parent.parent)
    command = [
        sys.executable, "-I", "-B", "-c", _VERIFY_EXPORT_BOOTSTRAP, package_root, "verify",
        "--export", str(export_dir.resolve()), "--problem", str(problem_dir.resolve()),
        "--reference", str(reference_root.resolve()), "--entrypoint", entrypoint,
        "--verifier", verifier, "--receipt", str(receipt.resolve(strict=False)),
    ]
    if expect_reference_digest is not None:
        command += ["--expect-reference-digest", expect_reference_digest]
    if expect_seed_sha256 is not None:
        command += ["--expect-seed-sha256", expect_seed_sha256]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout_sec, check=False)
    except subprocess.TimeoutExpired as exc:
        raise click.ClickException(
            f"verifier process timed out after {timeout_sec:g}s; no receipt is claimed"
        ) from exc
    if proc.stdout.strip():
        click.echo(proc.stdout.strip())
    if proc.returncode not in (0, 1, 2):
        detail = _bounded_redacted_cli_text(proc.stderr.strip(), 1000)
        raise click.ClickException(f"verifier process failed (exit {proc.returncode}): {detail}")
    if proc.stderr.strip():
        click.echo(_bounded_redacted_cli_text(proc.stderr.strip(), 1000), err=True)
    if proc.returncode == 0:
        click.echo(f"Receipt: {receipt}")
        click.echo("Boundary: local host subprocesses; not a security sandbox.")
    else:
        if receipt.is_file():
            click.echo(f"Receipt: {receipt}")
        raise click.exceptions.Exit(proc.returncode)


def _read_show_manifest(path: Path) -> dict:
    try:
        return _run_inspection.read_manifest(path)
    except RunInspectionError as exc:
        raise click.ClickException(str(exc)) from exc


def _iter_history_records(path: Path, *, archive_cell_upper_bound: int | None = None):
    """Compatibility seam for the generated run-artifact inventory."""
    return _run_inspection._iter_history_records(
        path,
        archive_cell_upper_bound=archive_cell_upper_bound,
    )


def _validator_boundary_artifact_summary(run_dir: Path) -> str | None:
    """Compatibility seam for the generated run-artifact inventory."""
    return _run_inspection._validator_boundary_artifact_summary(run_dir)


def _validate_manifest_run_artifact_bundle_report(
    manifest: dict,
    *,
    error_prefix: str,
) -> None:
    try:
        _run_inspection.validate_manifest_run_artifact_bundle_report(
            manifest,
            error_prefix=error_prefix,
        )
    except RunInspectionError as exc:
        raise click.ClickException(str(exc)) from exc


def _show_source_text(
    source: str,
    *,
    path: str | None = None,
    display_limit: int | None = _SHOW_SOURCE_DISPLAY_LIMIT,
    redact: bool = False,
) -> str:
    return _run_inspection.render_source(
        source,
        path=path,
        display_limit=display_limit,
        redact=redact,
    )


def _build_config(
    problem, *, max_generations=None, max_evaluations=None,
    max_runtime_seconds=None, max_llm_calls=None, max_llm_provider_attempts=None,
    seed=None, profile_path=None, backend=None, api_key_env=None, backends=(),
    **overrides,
):
    """Build the run Config: config.yaml < --config < --backend/--backends < flags.

    overrides takes further Config field values from CLI flags (see
    _RUN_CONFIG_OVERRIDE_FIELDS); None means "not given".
    """
    import yaml
    from libreevolve.core.config import Config, ConfigError
    from libreevolve.core.config_profiles import apply_cli_config_layers
    from libreevolve.core.yaml_utils import safe_load_unique
    cp = Path(problem.problem_dir) / "config.yaml"
    cfg, config_source = _load_problem_config_yaml(cp, safe_load_unique, yaml)
    problem.config_source = config_source
    valid = {f.name for f in dataclasses.fields(Config)}
    non_string_keys = [key for key in cfg if not isinstance(key, str)]
    if non_string_keys:
        formatted = _redacted_config_values(non_string_keys)
        raise ConfigError(f"config.yaml top-level config keys must be strings; got {formatted}")
    # #308: config.yaml < --config profile < --backend < explicit flags below.
    cfg, problem.config_source = apply_cli_config_layers(
        cfg, config_source, allowed_keys=valid,
        profile_path=profile_path, backend=backend, api_key_env=api_key_env,
    )
    unknown = sorted(set(cfg) - valid)
    if unknown:
        raise ConfigError(f"Unknown config keys in config.yaml: {_redacted_config_values(unknown)}")
    if "problem_name" in cfg:
        raise ConfigError(
            "config.yaml problem_name is not used by the CLI; use --run-name "
            "to choose the run directory"
        )
    effective = {k: v for k, v in cfg.items() if k in valid}
    if backends:
        from libreevolve.core.config_profiles import parse_backend_shorthand

        effective["backends"] = [parse_backend_shorthand(spec) for spec in backends]
        problem.config_source = dict(problem.config_source)
        problem.config_source["backends_override"] = [
            {"type": item["type"], "model": item["model"]} for item in effective["backends"]
        ]
    unknown_overrides = sorted(set(overrides) - valid)
    if unknown_overrides:
        raise TypeError(f"unknown config overrides: {unknown_overrides}")
    for name, value in (
        ("max_generations", max_generations),
        ("max_evaluations", max_evaluations),
        ("max_runtime_seconds", max_runtime_seconds),
        ("max_llm_calls", max_llm_calls),
        ("max_llm_provider_attempts", max_llm_provider_attempts),
        ("seed", seed),
        *sorted(overrides.items()),
    ):
        if value is not None:
            effective[name] = value
    if "prompt_format_options" in effective:
        from libreevolve.core.prompt_variants import (
            PromptVariantError,
            resolve_prompt_alternative_sources,
        )

        try:
            effective["prompt_format_options"] = resolve_prompt_alternative_sources(
                effective["prompt_format_options"], problem.problem_dir
            )
        except PromptVariantError as exc:
            raise ConfigError(str(exc)) from exc
    effective["problem_name"] = "unnamed"
    config = Config(**effective)
    config.problem_name = problem.name
    return config


def _load_problem_config_yaml(path: Path, safe_load_unique, yaml_module) -> tuple[dict, dict]:
    if _is_link(path):
        raise _config_file_error("config.yaml links are not supported")
    if not path.exists():
        return {}, {"path": "config.yaml", "status": "absent"}
    if not path.is_file():
        raise _config_file_error("config.yaml must be a regular file")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise _config_file_error(f"Failed to read config.yaml: {exc}", path) from exc
    source = {
        "path": "config.yaml",
        "status": "ok",
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "bytes": len(raw_bytes),
    }
    try:
        raw_config = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _config_file_error(f"Failed to read config.yaml as UTF-8: {exc}", path) from exc
    try:
        loaded = safe_load_unique(raw_config)
    except yaml_module.YAMLError as exc:
        raise _config_file_error(
            f"Failed to parse config.yaml: {redacted_yaml_error(exc)}",
            path,
        ) from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise _config_file_error("config.yaml must contain a YAML mapping at the top level")
    return dict(loaded), source


def _config_file_error(message: str, path: Path | None = None):
    from libreevolve.core.config import ConfigError

    text = str(message)
    if path is not None:
        text = text.replace(str(path), "config.yaml")
        try:
            resolved_path = str(path.resolve(strict=False))
        except OSError:
            resolved_path = ""
        if resolved_path:
            text = text.replace(resolved_path, "config.yaml")
    return ConfigError(redact_sensitive_text(text))


def _redacted_config_values(values: list[object]) -> str:
    rendered = ", ".join(sorted(repr(value) for value in values))
    return redact_sensitive_text(rendered)


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def _prepare_run_dir_for_cli(config) -> None:
    from libreevolve.core.database import prepare_run_directory, validate_run_directory_path

    log_root = Path(config.log_dir)
    run_dir = log_root / config.problem_name
    validate_run_directory_path(log_root, run_dir)
    prepare_run_directory(run_dir, config.run_collision_policy)


def _preflight_run_contracts(problem, config) -> None:
    from libreevolve.core.evaluator import preflight_evaluator_contracts

    preflight_evaluator_contracts(
        problem,
        config.eval_stages,
        validator_env_allowlist=config.validator_env_allowlist,
    )


def _preflight_llm_backends_if_needed(problem, config) -> None:
    if not _mutation_llm_can_run(problem, config):
        return
    from libreevolve.llm.ensemble import build_llm

    try:
        build_llm(config)
    except Exception as exc:
        raise click.ClickException(f"LLM backend preflight failed: {exc}") from exc


def _mutation_llm_can_run(problem, config) -> bool:
    if config.max_generations <= 0:
        return False
    if config.max_llm_calls is not None and config.max_llm_calls <= 0:
        return False
    if (
        config.max_llm_provider_attempts is not None
        and config.max_llm_provider_attempts <= 0
    ):
        return False
    if config.max_llm_tokens is not None and config.max_llm_tokens <= 0:
        return False
    if (
        config.max_llm_cost_microusd is not None
        and config.max_llm_cost_microusd <= 0
    ):
        return False
    if config.max_llm_seconds is not None and config.max_llm_seconds <= 0:
        return False
    if config.llm_role_provider_attempt_limits.get("mutation") == 0:
        return False
    if config.llm_role_token_limits.get("mutation") == 0:
        return False
    if config.llm_role_cost_microusd_limits.get("mutation") == 0:
        return False
    if config.llm_role_seconds_limits.get("mutation") == 0:
        return False
    seed_count = len(problem.initial_workspaces or problem.initial_programs)
    if config.max_evaluations is not None and config.max_evaluations <= seed_count:
        return False
    return True


def _bounded_redacted_cli_text(text: str, limit: int = 1000) -> str:
    rendered = redact_sensitive_text(text)
    if len(rendered) <= limit:
        return rendered
    return rendered[:limit] + "...<truncated>"


def _load_best_artifact_export_record(run_dir: Path) -> dict:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        manifest = load_strict_json_object(
            manifest_path,
            source="manifest.json",
        )
    except StrictJsonlError as exc:
        return {
            "status": "failed",
            "error": f"manifest read failed: {_bounded_redacted_cli_text(str(exc))}",
        }
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict):
        return {}
    export = runtime.get("best_artifact_export")
    return export if isinstance(export, dict) else {}
