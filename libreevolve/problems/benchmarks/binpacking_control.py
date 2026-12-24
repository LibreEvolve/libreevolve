"""Deterministic bin-packing vertical-slice control: seed vs evolved candidates.

This module re-scores the candidates of one completed bin-packing run on a
*held-out* verifier that the search never saw, and writes a provenance
artifact that records exactly what was compared.

Pipeline::

    evolve(load_problem(".../examples/bin_packing"), config)   # training only
    report = run_binpacking_control(run_dir)                    # held-out, post-search
    write_control_artifact(report, run_dir / "binpacking_control.json")

Held-out verifier
    :func:`holdout_cases` builds an immutable corpus from a local
    :class:`random.Random` seeded with ``holdout_seed``. Capacities and
    workload shapes differ from both the example's training corpus and its
    reporting holdout. The corpus lives in this module, outside the editable
    workspace, and is never rendered into prompts or used for selection or
    stopping decisions: :func:`run_binpacking_control` reads only finished run
    artifacts.

Candidate execution
    Each candidate runs in a fresh ``python -I`` subprocess with a timeout and
    ``PYTHONHASHSEED=0``. The subprocess only *produces* packings; every
    packing is verified in the calling process against the original immutable
    case (exact ``int`` items, bin capacity, and item multiplicities). A
    candidate therefore cannot change the verdict by tampering with the
    worker. The subprocess is a crash and timeout boundary, not a security
    sandbox.

Determinism
    The report contains no wall-clock values or absolute paths, so the same
    run directory, ``holdout_seed`` and candidate code produce a
    byte-identical artifact.

Honesty boundary
    Quality is the corpus volume lower bound divided by bins used. It
    compares candidates on one fixed corpus. It is not an optimality gap, it
    says nothing about other distributions, and a higher score for an evolved
    candidate is a vertical-slice check of the pipeline, not a reproduction of
    any published result.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
from typing import Any

BINPACKING_CONTROL_SCHEMA = "libreevolve.binpacking_control.v1"
HOLDOUT_VERIFIER_ID = "libreevolve.binpacking_holdout_verifier.v1"
DEFAULT_HOLDOUT_SEED = 4_194_301
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_MIN_EVOLVED = 2
MAX_HOLDOUT_SEED = 2**63 - 1

ROLE_SEED = "seed"
ROLE_EVOLVED = "evolved"

CLAIM_BOUNDARY = (
    "Engineering-preview vertical slice. Held-out quality is the corpus volume "
    "lower bound divided by bins used on one fixed, seeded corpus. It is not an "
    "optimality gap, does not generalize beyond this corpus, and is not evidence "
    "of any published or paper-level result."
)

_WORKER_MARKER = "__LIBREEVOLVE_BINPACKING_RESULT__"

# Runs in a fresh interpreter. It only produces packings; the parent verifies them.
_WORKER_SOURCE = r'''
import json, sys
marker = sys.argv[1]
out = sys.stdout
sys.stdout = sys.stderr
payload = json.loads(sys.stdin.read())

def shape(result):
    if type(result) is not list:
        return {"error": "result_not_list"}
    for bin_items in result:
        if type(bin_items) is not list:
            return {"error": "bin_not_list"}
        for item in bin_items:
            if type(item) is not int:
                return {"error": "item_not_int"}
    return {"bins": result}

results = []
try:
    namespace = {"__name__": "candidate"}
    exec(compile(payload["code"], "<candidate>", "exec"), namespace)
    pack = namespace.get("pack")
    if not callable(pack):
        results = {"error": "missing_pack"}
    else:
        for items, capacity in payload["cases"]:
            try:
                results.append(shape(pack(list(items), capacity)))
            except BaseException as exc:
                results.append({"error": "candidate_exception",
                                "exception_type": type(exc).__name__})
except BaseException as exc:
    results = {"error": "candidate_load_failed", "exception_type": type(exc).__name__}
out.write("\n" + marker + json.dumps(results) + "\n")
out.flush()
'''


class BinPackingControlError(ValueError):
    """Invalid control input or a run directory that cannot be compared."""


@dataclass(frozen=True)
class HoldoutCase:
    """One immutable held-out instance."""

    items: tuple[int, ...]
    capacity: int
    family: str

    @property
    def lower_bound_bins(self) -> int:
        return -(-sum(self.items) // self.capacity)


@dataclass(frozen=True)
class HoldoutVerification:
    """Held-out verdict for one candidate."""

    valid: bool
    quality: float
    total_bins: int
    lower_bound_bins: int
    case_count: int
    issue: str | None
    failing_case_index: int | None

    def to_record(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "quality": self.quality,
            "total_bins": self.total_bins,
            "lower_bound_bins": self.lower_bound_bins,
            "case_count": self.case_count,
            "issue": self.issue,
            "failing_case_index": self.failing_case_index,
        }


@dataclass(frozen=True)
class ControlCandidate:
    """A seed or evolved program taken from a completed run's artifacts."""

    program_id: str
    role: str
    generation: int
    parent_id: str | None
    code: str
    training_fitness: float | None
    training_valid: bool
    admitted: bool | None
    admission_reason: str | None
    sampling_eligible: bool | None

    @property
    def code_sha256(self) -> str:
        return _sha256_text(self.code)

    def training_record(self) -> dict[str, Any]:
        return {
            "fitness": self.training_fitness,
            "valid": self.training_valid,
            "admitted": self.admitted,
            "admission_reason": self.admission_reason,
            "sampling_eligible": self.sampling_eligible,
        }


@dataclass(frozen=True)
class CandidateResult:
    candidate: ControlCandidate
    holdout: HoldoutVerification

    def to_record(self) -> dict[str, Any]:
        candidate = self.candidate
        return {
            "program_id": candidate.program_id,
            "role": candidate.role,
            "generation": candidate.generation,
            "parent_id": candidate.parent_id,
            "code_sha256": candidate.code_sha256,
            "training": candidate.training_record(),
            "holdout": self.holdout.to_record(),
        }


@dataclass(frozen=True)
class BinPackingControlReport:
    """Seed and evolved candidates scored by one held-out verifier."""

    holdout_seed: int
    holdout_case_count: int
    holdout_cases_sha256: str
    source_run: Mapping[str, Any]
    results: tuple[CandidateResult, ...]
    excluded_evolved: tuple[Mapping[str, Any], ...]

    @property
    def seed_result(self) -> CandidateResult:
        return next(r for r in self.results if r.candidate.role == ROLE_SEED)

    @property
    def evolved_results(self) -> tuple[CandidateResult, ...]:
        return tuple(r for r in self.results if r.candidate.role == ROLE_EVOLVED)

    def comparison_record(self) -> dict[str, Any]:
        seed = self.seed_result.holdout
        valid_evolved = [r for r in self.evolved_results if r.holdout.valid]
        best = max(
            valid_evolved,
            key=lambda r: (r.holdout.quality, -r.candidate.generation),
            default=None,
        )
        seed_quality = seed.quality if seed.valid else None
        return {
            "seed_holdout_valid": seed.valid,
            "seed_holdout_quality": seed_quality,
            "evolved_evaluated": len(self.evolved_results),
            "evolved_holdout_valid": len(valid_evolved),
            "evolved_improving_on_seed": sum(
                1 for r in valid_evolved
                if seed_quality is not None and r.holdout.quality > seed_quality
            ),
            "best_evolved_program_id": best.candidate.program_id if best else None,
            "best_evolved_holdout_quality": best.holdout.quality if best else None,
            "best_evolved_delta_vs_seed": (
                best.holdout.quality - seed_quality
                if best is not None and seed_quality is not None
                else None
            ),
        }

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": BINPACKING_CONTROL_SCHEMA,
            "verifier": {
                "id": HOLDOUT_VERIFIER_ID,
                "holdout_seed": self.holdout_seed,
                "case_count": self.holdout_case_count,
                "cases_sha256": self.holdout_cases_sha256,
                "quality": "sum(lower_bound_bins) / sum(bins_used)",
                "execution": "fresh_python_subprocess_packings_verified_in_parent",
                "search_isolation": "evaluated_after_search_from_run_artifacts_only",
            },
            "source_run": dict(self.source_run),
            "candidates": [result.to_record() for result in self.results],
            "excluded_evolved": [dict(item) for item in self.excluded_evolved],
            "comparison": self.comparison_record(),
            "claim_boundary": CLAIM_BOUNDARY,
        }


# --------------------------------------------------------------------- corpus

def holdout_cases(seed: int = DEFAULT_HOLDOUT_SEED) -> tuple[HoldoutCase, ...]:
    """Return the held-out corpus; no global random state is touched."""

    seed = _require_seed(seed)
    rng = random.Random(seed)
    cases: list[HoldoutCase] = [
        HoldoutCase((), 19, "edge_empty"),
        HoldoutCase((19,), 19, "edge_full_item"),
        HoldoutCase((1,) * 41, 19, "edge_unit_items"),
    ]
    for capacity in (19, 61, 101):
        for size in (21, 50, 89):
            third = max(1, capacity // 3)
            triplets = [
                min(capacity, max(1, third + rng.randint(-2, 2))) for _ in range(size)
            ]
            heavy_tail = [
                rng.randint(1, max(1, capacity // 8))
                if rng.random() < 0.75
                else rng.randint(capacity // 2, capacity)
                for _ in range(size)
            ]
            triangular = [
                min(capacity, max(1, round(rng.triangular(1, capacity, 0.4 * capacity))))
                for _ in range(size)
            ]
            cases.append(HoldoutCase(tuple(triplets), capacity, "near_third"))
            cases.append(HoldoutCase(tuple(heavy_tail), capacity, "heavy_tail"))
            cases.append(HoldoutCase(tuple(triangular), capacity, "triangular"))
    return tuple(cases)


def holdout_cases_sha256(cases: Sequence[HoldoutCase]) -> str:
    """Digest of the corpus contents, recorded as provenance."""

    payload = [[list(case.items), case.capacity, case.family] for case in cases]
    return _sha256_text(json.dumps(payload, separators=(",", ":")))


# ------------------------------------------------------------------ verifier

def verify_packing(result: object, case: HoldoutCase) -> str | None:
    """Return ``None`` for a valid packing of ``case`` or an issue code."""

    if type(result) is not list:
        return "result_not_list"
    observed: Counter[int] = Counter()
    for bin_items in result:
        if type(bin_items) is not list:
            return "bin_not_list"
        if not bin_items:
            return "empty_bin"
        load = 0
        for item in bin_items:
            if type(item) is not int:
                return "item_not_int"
            if item <= 0 or item > case.capacity:
                return "item_out_of_range"
            load += item
        if load > case.capacity:
            return "bin_over_capacity"
        observed.update(bin_items)
    if observed != Counter(case.items):
        return "multiset_mismatch"
    return None


def verify_candidate(
    code: str,
    *,
    cases: Sequence[HoldoutCase] | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> HoldoutVerification:
    """Run ``code`` in a fresh subprocess and verify every packing here."""

    if not isinstance(code, str):
        raise BinPackingControlError("code must be a string")
    timeout_sec = _require_timeout(timeout_sec)
    corpus = tuple(holdout_cases() if cases is None else cases)
    lower_bound = sum(case.lower_bound_bins for case in corpus)

    def invalid(issue: str, index: int | None = None) -> HoldoutVerification:
        return HoldoutVerification(False, 0.0, 0, lower_bound, len(corpus), issue, index)

    raw, error = _run_worker(code, corpus, timeout_sec)
    if error is not None:
        return invalid(error)
    if isinstance(raw, dict):
        return invalid(str(raw.get("error", "worker_error")))
    if not isinstance(raw, list) or len(raw) != len(corpus):
        return invalid("worker_result_mismatch")
    total_bins = 0
    for index, (entry, case) in enumerate(zip(raw, corpus)):
        if not isinstance(entry, dict) or "bins" not in entry:
            issue = entry.get("error") if isinstance(entry, dict) else None
            return invalid(str(issue or "worker_result_mismatch"), index)
        issue = verify_packing(entry["bins"], case)
        if issue is not None:
            return invalid(issue, index)
        total_bins += len(entry["bins"])
    quality = lower_bound / total_bins if total_bins else 1.0
    return HoldoutVerification(True, quality, total_bins, lower_bound, len(corpus), None, None)


def _run_worker(
    code: str, cases: Sequence[HoldoutCase], timeout_sec: float
) -> tuple[object, str | None]:
    payload = json.dumps(
        {"code": code, "cases": [[list(c.items), c.capacity] for c in cases]}
    )
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="libreevolve-binpacking-") as workdir:
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-c", _WORKER_SOURCE, _WORKER_MARKER],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                cwd=workdir,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, "timeout"
    for line in reversed(completed.stdout.splitlines()):
        if line.startswith(_WORKER_MARKER):
            try:
                return json.loads(line[len(_WORKER_MARKER):]), None
            except ValueError:
                return None, "worker_output_unparseable"
    return None, "worker_no_result"


# -------------------------------------------------------------- run artifacts

def candidates_from_run(
    run_dir: str | Path,
) -> tuple[tuple[ControlCandidate, ...], tuple[dict[str, Any], ...]]:
    """Read the seed and training-valid evolved programs of a finished run.

    Returns ``(candidates, excluded_evolved)``. Evolved programs whose
    training evaluation was invalid are listed in ``excluded_evolved`` with
    their admission reason instead of being re-scored.
    """

    run_path = Path(run_dir)
    history = _read_jsonl(run_path / "history.jsonl")
    events = _read_jsonl(run_path / "archive_events.jsonl")
    admissions: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") == "admission" and isinstance(event.get("program_id"), str):
            admissions[event["program_id"]] = event

    candidates: list[ControlCandidate] = []
    excluded: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in history:
        program_id = row.get("id")
        generation = row.get("generation")
        code = row.get("code")
        if not isinstance(program_id, str) or type(generation) is not int:
            raise BinPackingControlError("history row lacks a string id or int generation")
        if not isinstance(code, str):
            raise BinPackingControlError(f"history row {program_id} lacks code")
        if program_id in seen:
            continue
        seen.add(program_id)
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        is_seed = generation == 0 and metadata.get("candidate_type", "seed") == "seed"
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        training_valid = metrics.get("is_valid") is True
        fitness = row.get("fitness")
        event = admissions.get(program_id, {})
        candidate = ControlCandidate(
            program_id=program_id,
            role=ROLE_SEED if is_seed else ROLE_EVOLVED,
            generation=generation,
            parent_id=row.get("parent_id") if isinstance(row.get("parent_id"), str) else None,
            code=code,
            training_fitness=float(fitness) if _is_finite_number(fitness) else None,
            training_valid=training_valid,
            admitted=event.get("admitted") if isinstance(event.get("admitted"), bool) else None,
            admission_reason=event.get("reason") if isinstance(event.get("reason"), str) else None,
            sampling_eligible=(
                event.get("sampling_eligible")
                if isinstance(event.get("sampling_eligible"), bool)
                else None
            ),
        )
        if not is_seed and not training_valid:
            excluded.append({
                "program_id": program_id,
                "generation": generation,
                "admission_reason": candidate.admission_reason,
                "reason": "invalid_training_evaluation",
            })
            continue
        candidates.append(candidate)
    return tuple(candidates), tuple(excluded)


def run_binpacking_control(
    run_dir: str | Path,
    *,
    holdout_seed: int = DEFAULT_HOLDOUT_SEED,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    min_evolved: int = DEFAULT_MIN_EVOLVED,
) -> BinPackingControlReport:
    """Score the run's seed and evolved candidates on the held-out verifier."""

    if type(min_evolved) is not int or min_evolved < 0:
        raise BinPackingControlError("min_evolved must be a non-negative int")
    cases = holdout_cases(holdout_seed)
    candidates, excluded = candidates_from_run(run_dir)
    seeds = [c for c in candidates if c.role == ROLE_SEED]
    evolved = [c for c in candidates if c.role == ROLE_EVOLVED]
    if len(seeds) != 1:
        raise BinPackingControlError(f"expected exactly one seed program, found {len(seeds)}")
    if len(evolved) < min_evolved:
        raise BinPackingControlError(
            f"expected at least {min_evolved} training-valid evolved candidates, "
            f"found {len(evolved)}"
        )
    ordered = [seeds[0], *sorted(evolved, key=lambda c: (c.generation, c.program_id))]
    results = tuple(
        CandidateResult(c, verify_candidate(c.code, cases=cases, timeout_sec=timeout_sec))
        for c in ordered
    )
    return BinPackingControlReport(
        holdout_seed=holdout_seed,
        holdout_case_count=len(cases),
        holdout_cases_sha256=holdout_cases_sha256(cases),
        source_run=_source_run_record(Path(run_dir)),
        results=results,
        excluded_evolved=excluded,
    )


def write_control_artifact(report: BinPackingControlReport, path: str | Path) -> Path:
    """Atomically write the report as canonical JSON and return the path."""

    target = Path(path)
    text = canonical_json(report.to_record())
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, target)
    return target


def canonical_json(record: Mapping[str, Any]) -> str:
    return json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n"


# ------------------------------------------------------------------- helpers

def _source_run_record(run_dir: Path) -> dict[str, Any]:
    files: dict[str, str | None] = {}
    for name in ("history.jsonl", "archive_events.jsonl", "manifest.json"):
        path = run_dir / name
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    return {"run_name": run_dir.name, "artifact_sha256": files}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise BinPackingControlError(f"missing run artifact: {path.name}")
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_constant=_reject_constant)
        except ValueError as exc:
            raise BinPackingControlError(f"{path.name}:{number} is not strict JSON") from exc
        if not isinstance(row, dict):
            raise BinPackingControlError(f"{path.name}:{number} is not a JSON object")
        rows.append(row)
    return rows


def _reject_constant(value: str) -> float:
    raise ValueError(f"non-finite JSON constant {value}")


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _require_seed(seed: object) -> int:
    if type(seed) is not int or not 0 <= seed <= MAX_HOLDOUT_SEED:
        raise BinPackingControlError("holdout_seed must be an int in [0, 2**63 - 1]")
    return seed


def _require_timeout(timeout_sec: object) -> float:
    if not _is_finite_number(timeout_sec) or timeout_sec <= 0:  # type: ignore[operator]
        raise BinPackingControlError("timeout_sec must be a positive finite number")
    return float(timeout_sec)  # type: ignore[arg-type]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "BINPACKING_CONTROL_SCHEMA",
    "CLAIM_BOUNDARY",
    "DEFAULT_HOLDOUT_SEED",
    "HOLDOUT_VERIFIER_ID",
    "BinPackingControlError",
    "BinPackingControlReport",
    "CandidateResult",
    "ControlCandidate",
    "HoldoutCase",
    "HoldoutVerification",
    "candidates_from_run",
    "canonical_json",
    "holdout_cases",
    "holdout_cases_sha256",
    "run_binpacking_control",
    "verify_candidate",
    "verify_packing",
    "write_control_artifact",
]
