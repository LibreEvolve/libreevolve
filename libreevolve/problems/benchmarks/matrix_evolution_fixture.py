"""Scripted four-seed evolution fixture for ``<2, 2, 2>`` (a control, not a search).

This **fixture** replays a deterministic, scripted proposal sequence through
the exact cascade of :mod:`.matrix_cascade_fixture`. Each seed starts from the
naive rank-8 scheme (the bundled problem's seed program). A run-local
:class:`random.Random` orders a fixed proposal pool: the broken controls, a
repeat of the naive scheme and Strassen's published rank-7 scheme. Every
proposal is evaluated against the current best, so it is promoted only if it
certifies exactly and lowers the rank. The best scheme, its lineage and every
rejection (with its stage and typed reason) are recorded.

What this shows: the cascade, exact certification and best-so-far archive
interact correctly on recorded data, and a scheme is retained only with an
exact certificate. What it does not show: any model's ability to find the
scheme. No LLM is called; the "proposals" are scripted. Strassen's scheme is a
classical result (1969); nothing here claims an AlphaEvolve result.

The run also emits a small publication bundle for the certified final scheme
(``algorithm.json`` and ``certificate.json``) that an independent reader can
re-check with :func:`~.matrix_certification.verify_certificate_record`.
Regenerate with ``python -m libreevolve.problems.benchmarks.matrix_evolution_fixture``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
from typing import Any, Sequence

from libreevolve.problems.benchmarks.matrix_cascade_fixture import (
    CONTROL_EXPECTATIONS,
    FIXTURE_SEEDS,
    SHAPE,
    TARGET_ID,
    FixtureIssue,
    canonical_json,
    control_decompositions,
    load_case_sets,
    run_matrix_cascade,
)
from libreevolve.problems.benchmarks.matrix_certification import (
    MatrixDecomposition,
    naive_decomposition,
    verify_certificate_record,
)

__all__ = [
    "EVOLUTION_FIXTURE_REPORT_SCHEMA",
    "EVOLUTION_SEED_RUN_SCHEMA",
    "MATRIX_EVOLUTION_ARTIFACT_DIR",
    "STRASSEN_BUNDLE_DIR",
    "matrix_evolution_fixture_artifacts",
    "run_matrix_evolution_seed",
    "run_matrix_evolution_fixture",
    "validate_matrix_evolution_fixture",
    "write_matrix_evolution_fixture",
]

EVOLUTION_FIXTURE_REPORT_SCHEMA = "libreevolve.matrix_evolution_fixture_report.v1"
EVOLUTION_SEED_RUN_SCHEMA = "libreevolve.matrix_evolution_seed_run.v1"
FIXTURE_MODE = "scripted_control"
EXPECTED_FINAL_RANK = 7

_ARTIFACTS = Path(__file__).resolve().parent / "artifacts"
MATRIX_EVOLUTION_ARTIFACT_DIR = _ARTIFACTS / "matrix_evolution_fixture" / "matrix" / TARGET_ID
STRASSEN_BUNDLE_DIR = _ARTIFACTS / "strassen_2x2_publication_bundle" / "matrix" / TARGET_ID

CLAIM_BOUNDARY = (
    "Scripted control fixture: a fixed proposal pool replayed in seeded order "
    "through the exact cascade. No model is called and no search ability is "
    "shown. The retained rank-7 scheme is Strassen's published 1969 algorithm; "
    "its certificate proves rank(<2,2,2>) <= 7 over Z and claims nothing new."
)


def _proposal_pool() -> dict[str, MatrixDecomposition]:
    """Scripted proposals: every cascade control plus a repeat of the seed."""

    pool = control_decompositions()
    pool["naive_rank8_repeat"] = naive_decomposition(2, 2, 2)
    return pool


def _candidate_id(generation: int, name: str, decomposition: MatrixDecomposition) -> str:
    digest = hashlib.sha256(
        json.dumps(decomposition.to_record(), sort_keys=True, default=repr).encode("utf-8")
    ).hexdigest()
    return f"gen-{generation}-{name}-{digest[:12]}"


def run_matrix_evolution_seed(seed: int) -> dict[str, Any]:
    """Replay the scripted proposals for one seed and return its run record."""

    rng = random.Random(seed)  # run-local; never reseeds the process
    case_sets = load_case_sets()
    pool = _proposal_pool()
    order = sorted(pool)
    rng.shuffle(order)

    seed_scheme = naive_decomposition(2, 2, 2)
    seed_result = run_matrix_cascade(
        seed_scheme, seed=seed, promotion_bound=9, case_sets=case_sets
    )
    if seed_result.certificate is None or not seed_result.certificate.certified:
        raise AssertionError("naive seed scheme must certify")
    best_id = _candidate_id(0, "seed_naive_rank8", seed_scheme)
    best_rank = seed_result.rank
    best_lineage: list[str] = []
    best_scheme = seed_scheme
    best_certificate = seed_result.certificate.to_record()
    history: list[dict[str, Any]] = [
        {
            "generation": 0,
            "candidate_id": best_id,
            "proposal": "seed_naive_rank8",
            "parent_id": None,
            "promoted": True,
            "failed_stage": None,
            "reason": None,
            "rank": best_rank,
            "best_rank_after": best_rank,
        }
    ]
    for generation, name in enumerate(order, start=1):
        scheme = pool[name]
        assert best_rank is not None
        result = run_matrix_cascade(
            scheme, seed=seed, promotion_bound=best_rank, case_sets=case_sets
        )
        candidate_id = _candidate_id(generation, name, scheme)
        parent_id = best_id
        if result.promoted:
            assert result.certificate is not None and result.certificate.certified
            best_lineage = best_lineage + [best_id]
            best_id, best_rank, best_scheme = candidate_id, result.rank, scheme
            best_certificate = result.certificate.to_record()
        history.append(
            {
                "generation": generation,
                "candidate_id": candidate_id,
                "proposal": name,
                "parent_id": parent_id,
                "promoted": result.promoted,
                "failed_stage": result.failed_stage,
                "reason": result.reason,
                "rank": result.rank,
                "best_rank_after": best_rank,
            }
        )
    return {
        "schema": EVOLUTION_SEED_RUN_SCHEMA,
        "fixture": True,
        "fixture_mode": FIXTURE_MODE,
        "llm_calls": 0,
        "target_id": TARGET_ID,
        "seed": seed,
        "proposal_order": order,
        "history": history,
        "final": {
            "candidate_id": best_id,
            "rank": best_rank,
            "lineage": best_lineage,
            "certificate": best_certificate,
            "decomposition": best_scheme.to_record(),
        },
    }


def run_matrix_evolution_fixture(
    seeds: Sequence[int] = FIXTURE_SEEDS,
) -> dict[str, str]:
    """Run all seeds; return ``{relative path: canonical JSON}`` for every artifact.

    Paths starting with ``bundle/`` belong to the Strassen publication bundle.
    """

    runs = {seed: run_matrix_evolution_seed(seed) for seed in seeds}
    files = {f"evolution_seed_{seed}.json": canonical_json(run) for seed, run in runs.items()}
    finals = {seed: run["final"] for seed, run in runs.items()}
    decompositions = {canonical_json(final["decomposition"]) for final in finals.values()}
    if len(decompositions) != 1:
        raise AssertionError("every seed must retain the same final scheme")
    algorithm = next(iter(finals.values()))["decomposition"]
    certificate = next(iter(finals.values()))["certificate"]
    known_names = {item.name for item in CONTROL_EXPECTATIONS} | {"naive_rank8_repeat"}
    report = {
        "schema": EVOLUTION_FIXTURE_REPORT_SCHEMA,
        "fixture": True,
        "fixture_mode": FIXTURE_MODE,
        "claim_ready": False,
        "claim_boundary": CLAIM_BOUNDARY,
        "llm_calls": 0,
        "target_id": TARGET_ID,
        "shape": list(SHAPE),
        "seeds": list(seeds),
        "proposal_pool": sorted(known_names),
        "per_seed": [
            {
                "seed": seed,
                "final_rank": run["final"]["rank"],
                "final_certified": run["final"]["certificate"]["certified"],
                "generations": len(run["history"]) - 1,
                "promotions": sum(1 for row in run["history"][1:] if row["promoted"]),
                "lineage_length": len(run["final"]["lineage"]),
                "sha256": "sha256:"
                + hashlib.sha256(files[f"evolution_seed_{seed}.json"].encode("utf-8")).hexdigest(),
            }
            for seed, run in runs.items()
        ],
        "final_certificate": certificate,
    }
    files["evolution_fixture_report.json"] = canonical_json(report)
    files["bundle/algorithm.json"] = canonical_json(algorithm)
    files["bundle/certificate.json"] = canonical_json(certificate)
    return files


def matrix_evolution_fixture_artifacts() -> dict[Path, str]:
    """Absolute target paths mapped to canonical JSON text."""

    out: dict[Path, str] = {}
    for name, text in run_matrix_evolution_fixture().items():
        if name.startswith("bundle/"):
            out[STRASSEN_BUNDLE_DIR / name[len("bundle/"):]] = text
        else:
            out[MATRIX_EVOLUTION_ARTIFACT_DIR / name] = text
    return out


def write_matrix_evolution_fixture() -> list[Path]:
    """(Re)write the committed evolution fixture and bundle atomically."""

    written = []
    for target, text in matrix_evolution_fixture_artifacts().items():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(text.encode("utf-8"))
        os.replace(tmp, target)
        written.append(target)
    return written


def validate_matrix_evolution_fixture(
    artifacts: dict[Path, str] | None = None,
) -> list[FixtureIssue]:
    """Compare committed artifacts with a fresh run and re-certify the bundle.

    ``artifacts`` maps paths to their *expected* text; it defaults to a fresh
    run. The stored bundle is re-checked independently of that run.
    """

    issues: list[FixtureIssue] = []
    fresh = artifacts if artifacts is not None else matrix_evolution_fixture_artifacts()
    for path, text in fresh.items():
        if not path.is_file():
            issues.append(FixtureIssue("missing_artifact", f"{path.name} is missing"))
            continue
        stored = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        if stored != text:
            issues.append(FixtureIssue("artifact_drift", f"{path.name} differs from a fresh run"))
    algorithm_path = STRASSEN_BUNDLE_DIR / "algorithm.json"
    certificate_path = STRASSEN_BUNDLE_DIR / "certificate.json"
    if algorithm_path.is_file() and certificate_path.is_file():
        verdict = verify_certificate_record(
            json.loads(certificate_path.read_text(encoding="utf-8")),
            json.loads(algorithm_path.read_text(encoding="utf-8")),
            expected_shape=SHAPE,
            max_rank=EXPECTED_FINAL_RANK,
        )
        if not verdict.certified:
            reason = verdict.reason.value if verdict.reason is not None else "unknown"
            issues.append(FixtureIssue("bundle_not_certified", f"{reason}: {verdict.detail}"))
    return issues


if __name__ == "__main__":  # pragma: no cover - maintenance entry point
    for path in write_matrix_evolution_fixture():
        print(path)
