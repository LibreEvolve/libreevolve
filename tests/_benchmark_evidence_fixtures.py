"""Shared offline fixtures for the #263 benchmark evidence tests.

Everything here is local: the bundled ``sorting`` seed is scored by its
reference verifier in local subprocesses, the Strassen 2x2 bundle is copied
from the package, and the "live" run artifacts are fictional files written by
the test itself to exercise the provenance checks. No model or network call
is made.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
from typing import Any

from libreevolve import cli_benchmarks as bench
from libreevolve.core.artifact_schema import LLM_CALL_RECORD_SCHEMA, versioned_record
from libreevolve.core.reference_verifier import ReferenceVerificationResult
from libreevolve.problems.benchmarks._evidence import hash_file
from libreevolve.problems.benchmarks.benchmark_hardening import (
    heldout_fingerprint,
    pin_benchmark_verifier,
    pin_inputs,
)
from libreevolve.problems.benchmarks.benchmark_run_contract import (
    RUN_CONTRACT_SCHEMA,
    BenchmarkRunContract,
    BenchmarkRunRecord,
    seed_result_from_verification,
    validate_run_contract,
)
from libreevolve.problems.benchmarks.matrix_evolution_fixture import STRASSEN_BUNDLE_DIR
from libreevolve.problems.benchmarks.result_certification import CLAIM_SCHEMA

SEEDS = (0, 1, 2)
PRECISION = 6
HELDOUT_CASE = [9, 3, 7, 1, 8]
ARTIFACTS = ("prompts.jsonl", "results.json")


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")


def sorting_verification() -> tuple[bench.BenchmarkSpec, ReferenceVerificationResult]:
    spec = bench.get_benchmark("sorting")
    return spec, bench.verify_benchmark(spec, bench.seed_workspace(spec), timeout_sec=60)


@dataclass
class SortingRun:
    root: Path
    contract: BenchmarkRunContract
    run_record: dict[str, Any]

    @property
    def artifact_root(self) -> Path:
        return self.root / "run"

    @property
    def verifier_root(self) -> Path:
        return self.root / "bundle"

    @property
    def input_root(self) -> Path:
        return self.root / "inputs"


def contract_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema": RUN_CONTRACT_SCHEMA,
        "contract_id": "sorting-synthetic-1",
        "benchmark": "sorting",
        "evidence_tier": "synthetic",
        "seeds": list(SEEDS),
        "min_seed_count": 3,
        "score_precision": PRECISION,
        "verifier_pin_digest": "0" * 64,
        "input_pins": {},
        "heldout_digests": [heldout_fingerprint(HELDOUT_CASE)],
        "expected_artifacts": list(ARTIFACTS),
    }
    record.update(overrides)
    return record


def build_sorting_run(root: Path, result: ReferenceVerificationResult) -> SortingRun:
    """Stage a pinned verifier, pinned inputs and run artifacts under ``root``."""

    pin = pin_benchmark_verifier("sorting", root / "bundle")
    inputs = root / "inputs"
    (inputs).mkdir(parents=True, exist_ok=True)
    (inputs / "config.yaml").write_text("max_iterations: 3\n", encoding="utf-8", newline="\n")
    shutil.copy(bench.problem_source("sorting") / "task_description.txt", inputs / "task_description.txt")
    pins = pin_inputs(inputs, ["config.yaml", "task_description.txt"])
    validation = validate_run_contract(
        contract_record(verifier_pin_digest=pin.digest, input_pins=pins)
    )
    assert validation.ok, validation.issues
    contract = validation.contract
    assert contract is not None
    seed_results = tuple(
        seed_result_from_verification(seed, result, precision=PRECISION, accepted=True)
        for seed in SEEDS
    )
    run_dir = root / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "prompts.jsonl").write_text(
        json.dumps({"role": "user", "text": "sort the list", "examples": [[3, 1, 2]]}) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    write_json(run_dir / "results.json", [item.to_record() for item in seed_results])
    artifacts = tuple((name, hash_file(run_dir / name)) for name in ARTIFACTS)
    record = BenchmarkRunRecord(
        contract_digest=contract.digest,
        benchmark="sorting",
        evidence_tier="synthetic",
        seed_results=seed_results,
        artifacts=artifacts,
    ).to_record()
    return SortingRun(root, contract, record)


def strassen_claim(root: Path, *, with_certificate: bool = True, **overrides: Any) -> dict[str, Any]:
    """Copy the packaged Strassen bundle under ``root`` and claim it."""

    target = root / "strassen"
    if not target.exists():
        shutil.copytree(STRASSEN_BUNDLE_DIR, target)
    artifacts = {"strassen/algorithm.json": hash_file(target / "algorithm.json")}
    claim: dict[str, Any] = {
        "schema": CLAIM_SCHEMA,
        "claim_id": "strassen-2x2-rank-7",
        "kind": "matrix_decomposition",
        "evidence_tier": "fixture",
        "decomposition_path": "strassen/algorithm.json",
        "expected_shape": [2, 2, 2],
        "claimed_rank": 7,
    }
    if with_certificate:
        artifacts["strassen/certificate.json"] = hash_file(target / "certificate.json")
        claim["certificate_path"] = "strassen/certificate.json"
    claim["artifacts"] = artifacts
    claim.update(overrides)
    return claim


def rehash_claim(claim: dict[str, Any], root: Path) -> dict[str, Any]:
    updated = dict(claim)
    updated["artifacts"] = {path: hash_file(root / path) for path in claim["artifacts"]}
    return updated


def sorting_candidate_claim(root: Path, score: str, **overrides: Any) -> dict[str, Any]:
    candidate = root / "candidate"
    candidate.mkdir(parents=True, exist_ok=True)
    shutil.copy(bench.problem_source("sorting") / "initial_programs" / "seed.py", candidate / "main.py")
    claim: dict[str, Any] = {
        "schema": CLAIM_SCHEMA,
        "claim_id": "sorting-seed",
        "kind": "benchmark_candidate",
        "evidence_tier": "synthetic",
        "benchmark": "sorting",
        "candidate_root": "candidate",
        "primary_file": "main.py",
        "score_precision": PRECISION,
        "claimed_score": score,
        "claimed_accepted": True,
        "artifacts": {"candidate/main.py": hash_file(candidate / "main.py")},
    }
    claim.update(overrides)
    return claim


def write_fictional_live_run(root: Path, calls: int = 2) -> dict[str, Any]:
    """Fictional run files shaped like a live run, to exercise provenance checks."""

    live = root / "live"
    write_json(live / "manifest.json", {"run": "fictional", "provider": "fictional"})
    rows = [
        json.dumps(versioned_record(LLM_CALL_RECORD_SCHEMA, {"call": index}), sort_keys=True)
        for index in range(calls)
    ]
    (live / "llm_calls.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
    return {
        "manifest_path": "live/manifest.json",
        "manifest_sha256": hash_file(live / "manifest.json"),
        "llm_calls_path": "live/llm_calls.jsonl",
        "llm_calls_sha256": hash_file(live / "llm_calls.jsonl"),
        "llm_call_count": calls,
    }
