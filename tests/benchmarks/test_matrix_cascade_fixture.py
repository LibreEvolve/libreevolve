"""Tests for the recorded 2x2 matrix multiplication cascade fixture."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import re
import shutil

import pytest

from libreevolve.core.stage_scheduler import STAGE_STATUS_PRUNED, StageGraph
from libreevolve.problems.benchmarks import matrix_cascade_fixture as mcf
from libreevolve.problems.benchmarks.matrix_cascade_fixture import (
    CONTROL_EXPECTATIONS,
    FIXTURE_SEEDS,
    MATRIX_CASCADE_ARTIFACT_DIR,
    MATRIX_CASCADE_STAGES,
    CascadeRejection,
    control_decompositions,
    run_matrix_cascade,
    validate_matrix_cascade_fixture,
)
from libreevolve.problems.benchmarks.matrix_certification import CertificationFailure

TYPED_REASONS = {r.value for r in CascadeRejection} | {r.value for r in CertificationFailure}


def test_stages_form_a_cheap_to_expensive_dag():
    graph = StageGraph.from_stage_specs(MATRIX_CASCADE_STAGES)
    assert not graph.is_linear  # explicit depends_on: scheduled by StageScheduler
    assert graph.order == tuple(stage["name"] for stage in MATRIX_CASCADE_STAGES)
    graph.require_increasing_levels([stage["level"] for stage in MATRIX_CASCADE_STAGES])
    checks = [s for s in MATRIX_CASCADE_STAGES if s["name"] != "rank_promotion"]
    costs = [s["estimated_cost"] for s in checks]
    assert costs == sorted(costs) and len(set(costs)) == len(costs)


@pytest.mark.parametrize("seed", FIXTURE_SEEDS)
@pytest.mark.parametrize("control", CONTROL_EXPECTATIONS, ids=lambda c: c.name)
def test_every_control_meets_its_pinned_outcome(control, seed):
    result = run_matrix_cascade(control.build(), seed=seed)
    assert result.promoted is control.promoted
    assert result.failed_stage == control.failed_stage
    assert result.reason == control.reason
    if result.reason is not None:
        assert result.reason in TYPED_REASONS
    if control.promoted:
        assert result.certificate is not None and result.certificate.certified
        assert result.rank == 7


def test_failure_prunes_later_stages_without_running_them():
    result = run_matrix_cascade(control_decompositions()["float_near_solution"], seed=0)
    assert result.trace["execution_order"] == ["exact_structure"]
    pruned = [s for s in result.trace["stages"] if s["status"] == STAGE_STATUS_PRUNED]
    assert [s["name"] for s in pruned] == [s["name"] for s in MATRIX_CASCADE_STAGES[1:]]
    assert all(s["prune_reason"] == "upstream_failed" for s in pruned)
    assert result.certificate is None


def test_naive_scheme_certifies_before_the_rank_gate_rejects_it():
    result = run_matrix_cascade(control_decompositions()["naive_rank8"], seed=2)
    assert result.certificate is not None and result.certificate.certified
    assert result.failed_stage == "rank_promotion"
    promoted = run_matrix_cascade(control_decompositions()["naive_rank8"], seed=2, promotion_bound=9)
    assert promoted.promoted


def test_seeds_change_case_order_not_verdict():
    orders = set()
    for seed in FIXTURE_SEEDS:
        trace = run_matrix_cascade(control_decompositions()["strassen_rank7"], seed=seed).trace
        main = next(s for s in trace["stages"] if s["name"] == "main_cases")
        orders.add(tuple(main["case_order"]))
        assert sorted(main["case_order"]) == list(range(12))
    assert len(orders) > 1


def test_run_does_not_touch_process_random_state():
    random.seed(1234)
    before = random.getstate()
    run_matrix_cascade(control_decompositions()["strassen_rank7"], seed=3)
    assert random.getstate() == before


def test_committed_fixture_matches_a_fresh_run():
    assert validate_matrix_cascade_fixture() == []


def test_case_pins_match_cases_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture_dir = mcf.MATRIX_EXAMPLE_FIXTURES
    case_names = ("smoke_cases", "main_cases")
    original_digests = {}
    for name in case_names:
        path = tmp_path / f"{name}.json"
        shutil.copyfile(fixture_dir / path.name, path)
        normalized = path.read_text(encoding="utf-8")
        original_digests[name] = "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    smoke_file = tmp_path / "smoke_cases.json"
    replacement = json.loads(smoke_file.read_text(encoding="utf-8"))
    replacement["cases"].pop()
    case_reads = []
    read_text = Path.read_text

    def read_case_text(path: Path, *args, **kwargs) -> str:
        if path.parent != fixture_dir or path.stem not in case_names:
            return read_text(path, *args, **kwargs)
        case_file = tmp_path / path.name
        contents = read_text(case_file, *args, **kwargs)
        if case_file == smoke_file and path.stem not in case_reads:
            smoke_file.write_text(json.dumps(replacement), encoding="utf-8")
        case_reads.append(path.stem)
        return contents

    monkeypatch.setattr(Path, "read_text", read_case_text)
    report, traces = mcf.run_matrix_cascade_fixture(seeds=(0,))
    stages = {stage["name"]: stage for stage in traces[0]["candidates"]["strassen_rank7"]["stages"]}
    assert stages["smoke_cases"]["cases_checked"] == 4
    assert stages["main_cases"]["cases_checked"] == 12
    assert report["case_set_sha256"] == original_digests
    assert sorted(case_reads) == sorted(case_names)


def test_drift_and_missing_artifacts_are_detected(tmp_path: Path):
    copy = tmp_path / "fixture"
    shutil.copytree(MATRIX_CASCADE_ARTIFACT_DIR, copy)
    # CRLF checkouts are tolerated.
    seed0 = copy / "cascade_seed_0.json"
    seed0.write_bytes(seed0.read_bytes().replace(b"\n", b"\r\n"))
    assert validate_matrix_cascade_fixture(copy) == []
    seed1 = copy / "cascade_seed_1.json"
    seed1.write_text(seed1.read_text(encoding="utf-8").replace('"promoted": true', '"promoted": false'), encoding="utf-8")
    (copy / "cascade_seed_2.json").unlink()
    codes = sorted(issue.code for issue in validate_matrix_cascade_fixture(copy))
    assert codes == ["artifact_drift", "missing_artifact"]


def test_report_is_labelled_as_a_fixture_and_hygienic():
    report = json.loads((MATRIX_CASCADE_ARTIFACT_DIR / "cascade_fixture_report.json").read_text(encoding="utf-8"))
    assert report["fixture"] is True
    assert report["claim_ready"] is False
    assert "no model" in report["claim_boundary"]
    assert all(control["matches_expectation"] for control in report["controls"])
    assert report["strassen_certificate"]["certified"] is True
    assert [a["seed"] for a in report["trace_artifacts"]] == list(FIXTURE_SEEDS)
    for path in MATRIX_CASCADE_ARTIFACT_DIR.iterdir():
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(/home/|/Users/|[A-Za-z]:\\\\|/tmp/|/private/)", text), path.name
        json.loads(text, parse_constant=lambda token: pytest.fail(f"non-finite {token}"))


def test_case_sets_fail_closed(tmp_path: Path):
    for name in ("smoke_cases", "main_cases"):
        shutil.copy(mcf.MATRIX_EXAMPLE_FIXTURES / f"{name}.json", tmp_path / f"{name}.json")
    assert len(mcf.load_case_sets(tmp_path)["main_cases"]) == 12
    doc = json.loads((tmp_path / "smoke_cases.json").read_text(encoding="utf-8"))
    doc["cases"][0]["a"][0][0] = 1.5
    (tmp_path / "smoke_cases.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        mcf.load_case_sets(tmp_path)
