"""Bundled problem registry and reference-verifier benchmarks for the CLI (#285).

Two things live here so that ``libreevolve/cli.py`` stays a thin command layer:

* :func:`registered_problems` lists the bundled example problems that
  ``libreevolve init --problem <name>`` can scaffold, and
  :func:`scaffold_problem` copies one into a new directory and runs the
  offline preflight (problem loading, config validation, evaluator contract
  checks). Preflight never builds an LLM client and never makes a provider
  call.
* :data:`BENCHMARKS` lists the bundled problems whose ``validate.py`` also
  implements the #585/#603 reference-bundle protocol (``reference_cases`` /
  ``reference_score``). :func:`verify_benchmark` stages that verifier into a
  fresh, hash-pinned reference bundle outside the candidate, then scores a
  candidate through :func:`libreevolve.core.reference_verifier.run_reference_verification`.

Honesty boundary: the reference verifier and the candidate run as local
subprocesses of the same user. That is **not a security sandbox**. A receipt
records what was evaluated, it is not evidence of external reproducibility,
and a rejection with ``reference_cases_empty`` means zero observations, which
is never reported as a pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import files
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.reference_verifier import (
    ReferenceBundleError,
    ReferencePin,
    ReferenceVerificationResult,
    pin_reference_bundle,
    run_reference_verification,
)

#: Name the staged verifier gets inside every generated reference bundle.
REFERENCE_VERIFIER_NAME = "verify.py"

#: Directory names never copied when scaffolding a bundled problem.
_SCAFFOLD_IGNORE = ("__pycache__", "*.pyc", "*.pyo")

#: Upper bound on files read from a candidate directory for ``benchmark verify``.
MAX_CANDIDATE_FILES = 1_000


class CliProblemError(ValueError):
    """A bundled problem name, destination or candidate is not usable."""


@dataclass(frozen=True)
class BenchmarkSpec:
    """A bundled problem whose validator doubles as a reference verifier.

    ``fixture_dirs`` are directories (relative to the problem) that the
    reference verifier reads from its bundle root; they are copied into the
    pinned bundle next to the verifier. ``entrypoint`` is the function the
    candidate process calls once per reference case.
    """

    name: str
    problem: str
    entrypoint: str
    description: str
    fixture_dirs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "problem": self.problem,
            "entrypoint": self.entrypoint,
            "description": self.description,
            "fixture_dirs": list(self.fixture_dirs),
        }


BENCHMARKS: tuple[BenchmarkSpec, ...] = (
    BenchmarkSpec(
        "circle_packing", "circle_packing", "solve",
        "26 disjoint circles in the unit square; exact rational checks.",
    ),
    BenchmarkSpec(
        "matrix_multiplication", "matrix_multiplication", "solve",
        "2x2 matrix multiplication rank decomposition; exact tensor check.",
        fixture_dirs=("fixtures",),
    ),
    BenchmarkSpec(
        "sorting", "sorting", "sort_list",
        "Sort fixed integer lists; correctness on every case.",
    ),
    BenchmarkSpec(
        "sorting_network_8", "sorting_network_8", "network",
        "8-wire sorting network; 0-1 principle check, size and depth.",
    ),
    BenchmarkSpec(
        "sorting_network_9", "sorting_network_9", "network",
        "9-wire sorting network; 0-1 principle check, size and depth.",
    ),
    BenchmarkSpec(
        "workspace_math", "workspace_math", "solve",
        "Multi-file workspace; every reference case must return its answer.",
    ),
)


def benchmark_names() -> tuple[str, ...]:
    return tuple(spec.name for spec in BENCHMARKS)


def get_benchmark(name: str) -> BenchmarkSpec:
    for spec in BENCHMARKS:
        if spec.name == name:
            return spec
    raise CliProblemError(
        f"unknown benchmark {name!r}; choose one of: {', '.join(benchmark_names())}"
    )


# ---------------------------------------------------------------- problems


def examples_root() -> Path:
    """Directory of the bundled example problems, as installed."""
    return Path(str(files("libreevolve.problems.examples")))


def registered_problems() -> tuple[str, ...]:
    """Bundled problems ``init`` can scaffold: example dirs with seed programs."""
    root = examples_root()
    names = [
        entry.name
        for entry in root.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(("_", "."))
        and (entry / "initial_programs").is_dir()
    ]
    return tuple(sorted(names))


def problem_source(name: str) -> Path:
    if name not in registered_problems():
        raise CliProblemError(
            f"unknown problem {name!r}; choose one of: {', '.join(registered_problems())}"
        )
    return examples_root() / name


@dataclass(frozen=True)
class PreflightReport:
    """Outcome of the offline preflight; no provider was contacted."""

    problem: str
    seed_count: int
    evaluator_contracts: int
    backends: tuple[str, ...]
    mutation_llm_enabled: bool


def offline_preflight(problem_dir: Path) -> PreflightReport:
    """Load the problem, validate its config and evaluator contracts.

    Builds no LLM client and makes no provider call. Raises ``ValueError``
    (``ConfigError`` included) or ``OSError`` on failure.
    """
    from libreevolve.cli import _build_config, _mutation_llm_can_run
    from libreevolve.problems.loader import load_problem

    problem = load_problem(problem_dir)
    seeds = len(problem.initial_workspaces or problem.initial_programs)
    if seeds == 0:
        raise CliProblemError("problem has no seed programs")
    config = _build_config(problem)
    config.validate()
    contracts = _evaluator_contract_count(problem, config)
    labels = tuple(
        f"{backend.get('type', '?')}:{backend.get('model', '?')}"
        for backend in config.backends
    )
    return PreflightReport(
        problem=problem.name,
        seed_count=seeds,
        evaluator_contracts=contracts,
        backends=labels,
        mutation_llm_enabled=_mutation_llm_can_run(problem, config),
    )


def _evaluator_contract_count(problem, config) -> int:
    from libreevolve.core.evaluator import preflight_evaluator_contracts

    # The same evaluator checks ``libreevolve run`` makes before any artifact.
    return len(
        preflight_evaluator_contracts(
            problem,
            config.eval_stages,
            validator_env_allowlist=config.validator_env_allowlist,
        )
    )


def scaffold_problem(
    name: str,
    destination: Path,
    *,
    config_yaml: str | None = None,
    extra_dirs: tuple[str, ...] = (),
) -> PreflightReport:
    """Copy bundled problem ``name`` into new directory ``destination``.

    ``config_yaml``, when given, is written as the task's ``config.yaml`` and
    ``extra_dirs`` are created empty (for example a Codex working directory
    kept outside the evaluator files). The destination must not exist. When
    the offline preflight fails, the directory this call created is removed
    again so no half-valid task is left.
    """
    source = problem_source(name)
    if destination.exists() or destination.is_symlink():
        raise CliProblemError("Destination already exists. Choose a new directory.")
    if config_yaml is not None and (source / "config.yaml").exists():
        raise CliProblemError(f"problem {name!r} ships its own config.yaml")
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(*_SCAFFOLD_IGNORE))
    try:
        for rel in extra_dirs:
            (destination / rel).mkdir()
        if config_yaml is not None:
            with open(destination / "config.yaml", "w", encoding="utf-8", newline="\n") as handle:
                handle.write(config_yaml)
        return offline_preflight(destination)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def problem_ships_config(name: str) -> bool:
    return (problem_source(name) / "config.yaml").exists()


# -------------------------------------------------------------- benchmarks


def build_reference_bundle(spec: BenchmarkSpec, bundle_root: Path) -> ReferencePin:
    """Stage ``spec``'s verifier (and fixtures) into ``bundle_root`` and pin it.

    The bundle holds only the verifier and its fixtures, never a seed program,
    so a seed candidate cannot hold bundle bytes.
    """
    source = problem_source(spec.problem)
    bundle_root.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(source / "validate.py", bundle_root / REFERENCE_VERIFIER_NAME)
    for rel in spec.fixture_dirs:
        shutil.copytree(
            source / rel, bundle_root / rel,
            ignore=shutil.ignore_patterns(*_SCAFFOLD_IGNORE),
        )
    return pin_reference_bundle(bundle_root, REFERENCE_VERIFIER_NAME)


def seed_workspace(spec: BenchmarkSpec) -> CandidateWorkspace:
    """The bundled seed of ``spec`` as a candidate workspace."""
    from libreevolve.problems.loader import load_problem

    problem = load_problem(problem_source(spec.problem))
    if problem.initial_workspaces:
        return problem.initial_workspaces[0]
    if problem.initial_programs:
        return CandidateWorkspace.from_code(problem.initial_programs[0])
    raise CliProblemError(f"benchmark {spec.name!r} has no seed program")


def candidate_workspace(path: Path, primary_file: str | None = None) -> CandidateWorkspace:
    """Read a candidate file, or a directory of files, as a workspace."""
    if path.is_symlink():
        raise CliProblemError("candidate path must not be a link")
    if path.is_file():
        try:
            code = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CliProblemError(f"could not read candidate file: {exc}") from exc
        return CandidateWorkspace.from_code(code, path=primary_file or "main.py")
    if not path.is_dir():
        raise CliProblemError("candidate must be a file or a directory")
    contents: dict[str, str | bytes] = {}
    for current, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo")):
                continue
            file_path = Path(current) / name
            if file_path.is_symlink():
                raise CliProblemError("candidate directory must not contain links")
            rel = file_path.relative_to(path).as_posix()
            try:
                raw = file_path.read_bytes()
            except OSError as exc:
                raise CliProblemError(f"could not read candidate file {rel!r}: {exc}") from exc
            # Text files stay text; anything else is kept as a binary static file.
            try:
                contents[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                contents[rel] = raw
            if len(contents) > MAX_CANDIDATE_FILES:
                raise CliProblemError(
                    f"candidate directory has more than {MAX_CANDIDATE_FILES} files"
                )
    if not contents:
        raise CliProblemError("candidate directory has no files")
    primary = primary_file or ("main.py" if "main.py" in contents else None)
    if primary is None or primary not in contents:
        raise CliProblemError("candidate directory needs --primary-file (or a main.py)")
    try:
        return CandidateWorkspace(files=contents, primary_file=primary)
    except ValueError as exc:
        raise CliProblemError(f"invalid candidate workspace: {exc}") from exc


def verify_benchmark(
    spec: BenchmarkSpec,
    workspace: CandidateWorkspace,
    *,
    reference_bundle: Path | None = None,
    entrypoint: str | None = None,
    forbidden_roots: tuple[Path, ...] = (),
    timeout_sec: float = 60.0,
) -> ReferenceVerificationResult:
    """Score ``workspace`` with ``spec``'s independent reference verifier.

    With ``reference_bundle`` the caller's own directory (holding
    ``verify.py``) is pinned instead of the bundled verifier. A verifier that
    yields no cases is rejected with ``reference_cases_empty``.
    """
    with tempfile.TemporaryDirectory(
        prefix="libreevolve-benchmark-", ignore_cleanup_errors=True
    ) as tmp:
        if reference_bundle is None:
            pin = build_reference_bundle(spec, Path(tmp) / "bundle")
        else:
            pin = pin_reference_bundle(reference_bundle, REFERENCE_VERIFIER_NAME)
        return run_reference_verification(
            workspace,
            pin,
            entrypoint=entrypoint or spec.entrypoint,
            candidate_timeout_sec=timeout_sec,
            verifier_timeout_sec=timeout_sec,
            forbidden_roots=forbidden_roots,
        )


__all__ = [
    "BENCHMARKS",
    "BenchmarkSpec",
    "CliProblemError",
    "PreflightReport",
    "REFERENCE_VERIFIER_NAME",
    "ReferenceBundleError",
    "benchmark_names",
    "build_reference_bundle",
    "candidate_workspace",
    "examples_root",
    "get_benchmark",
    "offline_preflight",
    "problem_ships_config",
    "problem_source",
    "registered_problems",
    "scaffold_problem",
    "seed_workspace",
    "verify_benchmark",
]
