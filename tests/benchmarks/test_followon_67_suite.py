"""Offline lint and smoke checks for the follow-on 67-problem audit (#343)."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable

import pytest

from libreevolve.problems.benchmarks import followon_67_suite as suite

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def audit() -> dict[str, Any]:
    return suite.load_audit()


def _problem(data: dict[str, Any], pid: str) -> dict[str, Any]:
    return next(p for p in data["problems"] if p["id"] == pid)


def test_committed_audit_is_valid(audit: dict[str, Any]) -> None:
    report = suite.check_audit(audit, REPO_ROOT)
    assert report.issues == ()
    assert report.valid


def test_exactly_67_unique_ids_in_page_order(audit: dict[str, Any]) -> None:
    ids = [p["id"] for p in audit["problems"]]
    assert len(ids) == 67 == len(set(ids))
    assert ids == list(suite.EXPECTED_IDS)
    assert [p["paper"]["problem"] for p in audit["problems"]] == list(suite.EXPECTED_PAPER_PROBLEMS)


def test_page_68_is_recorded_as_a_duplicate_not_counted(audit: dict[str, Any]) -> None:
    (excluded,) = audit["excluded_pages"]
    assert excluded["page"] == 68 and excluded["duplicate_of"] == 67
    assert all(p["page"] != 68 for p in audit["problems"])


def test_status_counts(audit: dict[str, Any]) -> None:
    report = suite.check_audit(audit, REPO_ROOT)
    assert report.status_counts == {
        "bundled_verified": 1,
        "verifier_only": 8,
        "contract_only": 52,
        "not_attempted": 6,
    }
    assert sum(report.status_counts.values()) == 67


def test_readme_counts_match_audit(audit: dict[str, Any]) -> None:
    readme = (suite.AUDIT_DIR / "README.md").read_text(encoding="utf-8")
    counts = {
        line.split("|")[1].strip(" `"): int(line.split("|")[-2])
        for line in readme.splitlines()
        if line.startswith("| `")
    }
    assert counts == suite.check_audit(audit, REPO_ROOT).status_counts


def test_only_tested_verifiers_back_verified_statuses(audit: dict[str, Any]) -> None:
    linked = {
        p["id"]: p["libreevolve"]
        for p in audit["problems"]
        if p["libreevolve"]["status"] in ("bundled_verified", "verifier_only")
    }
    assert set(linked) == {
        "ae-math-05", "ae-math-08", "ae-math-13", "ae-math-34", "ae-math-35",
        "ae-math-36", "ae-math-44", "ae-math-48", "ae-math-49",
    }
    assert linked["ae-math-13"]["benchmark"] is None
    assert linked["ae-math-13"]["verifiers"] == [
        "libreevolve/problems/benchmarks/cohn_elkies.py::verify_signs"
    ]
    assert linked["ae-math-13"]["tests"] == [
        "tests/benchmarks/test_cohn_elkies_signs.py::test_dimension_eight_linear_witness"
    ]
    assert linked["ae-math-36"]["benchmark"] == "circle_packing"
    for le in linked.values():
        assert le["verifiers"] and le["tests"]


def test_shape_packing_links_exact_hexagon_verifier(audit: dict[str, Any]) -> None:
    entry = _problem(audit, "ae-math-35")["libreevolve"]
    assert entry["status"] == "verifier_only"
    assert entry["verifiers"] == [
        "libreevolve/problems/benchmarks/hexagon_packing.py::verify_hexagon_packing"
    ]
    assert "tests/benchmarks/test_hexagon_packing.py::test_spacious_grid" in entry["tests"]


def test_fourier_smoke_failure_is_reported_independently(
    audit: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from libreevolve.problems.benchmarks import cohn_elkies

    invalid = cohn_elkies.verify_signs([1], 8, 9)
    monkeypatch.setattr(cohn_elkies, "verify_signs", lambda *args: invalid)
    results = suite.run_smoke_checks(audit)
    assert not results["libreevolve/problems/benchmarks/cohn_elkies.py::verify_signs"]
    assert results["libreevolve/problems/benchmarks/hexagon_packing.py::verify_hexagon_packing"]
    assert results["libreevolve/problems/benchmarks/sums_differences/validate.py::verify"]


def test_sum_difference_verifier_is_linked_and_smoked(audit: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from libreevolve.problems.benchmarks.sums_differences import validate

    le = _problem(audit, "ae-math-44")["libreevolve"]
    verifier = "libreevolve/problems/benchmarks/sums_differences/validate.py::verify"
    assert le["status"] == "verifier_only"
    assert le["problem_dir"] is None and le["benchmark"] is None
    assert le["verifiers"] == [verifier]
    assert "tests/benchmarks/test_sums_differences.py::test_asymmetric_hand_counted_witness" in le["tests"]
    assert suite.run_smoke_checks(audit)[verifier]
    monkeypatch.setattr(validate, "verify", lambda _: {"is_valid": True, "sum_count": 0, "difference_count": 13})
    assert not suite.run_smoke_checks(audit)[verifier]


def test_every_linked_verifier_passes_its_smoke_check(audit: dict[str, Any]) -> None:
    results = suite.run_smoke_checks(audit)
    assert results and all(results.values()), results
    named = {v for p in audit["problems"] for v in p["libreevolve"]["verifiers"]}
    assert named == set(results) <= set(suite.SMOKE_CHECKS)


def test_overlap_is_loadable_by_path_without_cli_registration(audit: dict[str, Any]) -> None:
    from libreevolve.cli_benchmarks import benchmark_names
    from libreevolve.problems.loader import load_problem

    entry = _problem(audit, "ae-math-05")["libreevolve"]
    path = "libreevolve/problems/benchmarks/erdos_overlap"
    assert entry["status"] == "verifier_only"
    assert entry["problem_dir"] is None and entry["benchmark"] is None
    assert "erdos_overlap" not in benchmark_names()
    assert path in entry["scope"]
    assert load_problem(REPO_ROOT / path).initial_workspaces


@pytest.mark.parametrize("field", ["problem_dir", "benchmark"])
def test_verifier_only_requires_null_registration_fields(audit: dict[str, Any], field: str) -> None:
    data = copy.deepcopy(audit)
    _problem(data, "ae-math-05")["libreevolve"][field] = "erdos_overlap"
    report = suite.check_audit(data, REPO_ROOT)
    assert any("problem_dir and benchmark must be null" in issue for issue in report.issues)


def test_overlap_smoke_check_uses_the_seed(monkeypatch) -> None:
    from libreevolve.problems.benchmarks.erdos_overlap.initial_programs import seed

    monkeypatch.setattr(seed, "construct", lambda: [(1, 1), (0, 1)])
    assert not suite._smoke_erdos_overlap()


def test_smoke_checks_are_deterministic() -> None:
    first = {name: check() for name, check in suite.SMOKE_CHECKS.items()}
    second = {name: check() for name, check in suite.SMOKE_CHECKS.items()}
    assert first == second and all(first.values())


def test_repository_status_copy_matches_audit(audit: dict[str, Any]) -> None:
    for pages in suite.REPOSITORY_STATUS.values():
        assert pages <= set(range(1, 68))
    listed = [page for pages in suite.REPOSITORY_STATUS.values() for page in pages]
    assert len(listed) == len(set(listed)) == 43


def test_sourced_values_carry_citations(audit: dict[str, Any]) -> None:
    for problem in audit["problems"]:
        for key in ("best", "previous_best", "later_best"):
            value = problem["reported"][key]
            if value["state"] == "sourced":
                assert value["value"] and value["citation"].startswith("arXiv:2511.02864v3")
            else:
                assert value["value"] is None


def test_audit_imports_no_search_or_llm_code() -> None:
    source = Path(suite.__file__).read_text(encoding="utf-8")
    for forbidden in ("libreevolve.llm", "libreevolve.core.loop", "urllib", "requests", "socket"):
        assert forbidden not in source


def _mutated(audit: dict[str, Any], mutate: Callable[[dict[str, Any]], None]) -> suite.AuditReport:
    data = copy.deepcopy(audit)
    mutate(data)
    return suite.check_audit(data, REPO_ROOT)


def _drop_last(d: dict[str, Any]) -> None:
    d["problems"].pop()


def _duplicate(d: dict[str, Any]) -> None:
    d["problems"][1]["id"] = "ae-math-01"


def _missing_verifier(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-08")["libreevolve"]["verifiers"] = [
        "libreevolve/problems/benchmarks/geometry_validators.py::no_such_function"
    ]


def _missing_file(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-34")["libreevolve"]["tests"] = ["tests/benchmarks/test_nope.py::test_x"]


def _missing_problem_dir(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-36")["libreevolve"]["problem_dir"] = "libreevolve/problems/examples/no_such"


def _overclaim(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["libreevolve"]["status"] = "verifier_only"


def _unregistered_benchmark(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-36")["libreevolve"]["benchmark"] = "not_a_benchmark"


def _wrong_repo_status(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["reported"]["repository_status"] = "matched_optimal"


def _uncited_value(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["reported"]["best"]["citation"] = ""


def _unsourced_with_value(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-09")["reported"]["best"] = {"state": "unsourced", "value": "1", "citation": None}


def _bad_enum(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["contract"]["scoring"] = "approximately"


def _absolute_path(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["notes"] = "see /home/someone/notes"


def _escaping_path(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-36")["libreevolve"]["problem_dir"] = "../outside"


def _wrong_paper_locator(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-66")["paper"]["problem"] = "6.66"


def _drop_excluded(d: dict[str, Any]) -> None:
    d["excluded_pages"] = []


def _extra_key(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-02")["verified"] = True


def _non_test_node(d: dict[str, Any]) -> None:
    _problem(d, "ae-math-48")["libreevolve"]["tests"] = [
        "libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_heilbronn"
    ]


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (_drop_last, "expected 67 problems"),
        (_duplicate, "duplicate id"),
        (_missing_verifier, "is not defined in"),
        (_missing_file, "does not exist"),
        (_missing_problem_dir, "has no validate.py"),
        (_overclaim, "verifier_only needs a verifier"),
        (_unregistered_benchmark, "not a registered benchmark"),
        (_wrong_repo_status, "repository_status"),
        (_uncited_value, "citation"),
        (_unsourced_with_value, "must have value null"),
        (_bad_enum, "is not one of"),
        (_absolute_path, "absolute POSIX path"),
        (_escaping_path, "repository-relative"),
        (_wrong_paper_locator, "paper.problem"),
        (_drop_excluded, "excluded_pages"),
        (_extra_key, "unexpected keys"),
        (_non_test_node, "is not a tests/"),
    ],
)
def test_lint_rejects_bad_audits(audit: dict[str, Any], mutate: Callable[[dict[str, Any]], None], fragment: str) -> None:
    report = _mutated(audit, mutate)
    assert not report.valid
    assert any(fragment in issue for issue in report.issues), report.issues


@pytest.mark.parametrize("bad", [None, [], "text", {"schema": "x"}, {"problems": 5}])
def test_lint_fails_closed_on_malformed_documents(bad: Any) -> None:
    report = suite.check_audit(bad, REPO_ROOT)
    assert not report.valid and report.issues


def test_cli_exit_code(tmp_path: Path, audit: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    assert suite.main(["--repo-root", str(REPO_ROOT)]) == 0
    bad = copy.deepcopy(audit)
    bad["problems"].pop()
    path = tmp_path / "bad.json"
    import json

    path.write_text(json.dumps(bad), encoding="utf-8")
    assert suite.main(["--audit", str(path), "--repo-root", str(REPO_ROOT)]) == 1
    assert "expected 67 problems" in capsys.readouterr().out
