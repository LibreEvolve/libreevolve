"""Offline tests for the bundled example scope classifier (#828)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from libreevolve.cli_benchmarks import registered_problems
from libreevolve.problems.benchmarks.example_scope import (
    EXAMPLE_BENCHMARK_SCOPE_SCHEMA,
    QUICKSTART_FIXTURES,
    RECORD_KEYS,
    SCOPE_LEVELS,
    ExampleScopeError,
    ExampleScopeIssue,
    bundled_example_scope,
    check_example_scope_coverage,
    discover_example_directories,
    example_benchmark_scope_records,
    example_scope_digest,
    examples_root,
    parse_example_scope_records,
    render_example_scope_summary,
    validate_example_scope,
)

REPO_EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


def _reasons(excinfo: pytest.ExceptionInfo[ExampleScopeError]) -> set[str]:
    return set(excinfo.value.reasons)


def _record(name: str, **overrides: object) -> dict[str, object]:
    record = next(r for r in example_benchmark_scope_records() if r["problem_id"] == name)
    record.update(overrides)
    return record


def _fake_tree(root: Path, names: list[str]) -> Path:
    for name in names:
        (root / name / "initial_programs").mkdir(parents=True)
    return root


# ------------------------------------------------------------------ coverage


def test_every_real_example_directory_is_classified() -> None:
    directories = discover_example_directories(REPO_EXAMPLES)

    assert directories, "expected bundled examples in the source tree"
    assert {r.problem_id for r in bundled_example_scope()} == set(directories)
    report = validate_example_scope(root=REPO_EXAMPLES)
    assert [r.problem_id for r in report.records] == list(directories)


def test_discovery_matches_the_init_problem_registry() -> None:
    assert discover_example_directories() == registered_problems()
    assert discover_example_directories(examples_root()) == registered_problems()


def test_installed_tree_validates_by_default() -> None:
    report = validate_example_scope()

    assert report.comparable_problem_ids == ()
    assert report.smoke_only is False
    assert dict(report.level_counts) == {
        "smoke": sum(r.level == "smoke" for r in report.records),
        "toy": sum(r.level == "toy" for r in report.records),
        "benchmark": sum(r.level == "benchmark" for r in report.records),
    }


def test_no_bundled_example_claims_alphaevolve_comparability() -> None:
    for record in example_benchmark_scope_records():
        assert record["alphaevolve_comparable"] is False, record["problem_id"]


def test_quickstart_and_contract_fixtures_are_smoke() -> None:
    levels = {r.problem_id: r.level for r in bundled_example_scope()}

    assert QUICKSTART_FIXTURES == {"hello_world", "sorting"}
    for name in (
        "hello_world",
        "sorting",
        "embedded_evaluate_math",
        "workspace_math",
        "candidate_runner_expression",
        "candidate_runner_c",
        "candidate_runner_cpp",
        "candidate_runner_rust",
        "candidate_runner_python_oci",
    ):
        assert levels[name] == "smoke", name
    assert levels["matrix_multiplication"] == "toy"
    assert levels["matrix_4x4_complex"] == "benchmark"
    assert levels["quantum_syndrome_decoder"] == "benchmark"


def test_unknown_example_directory_is_rejected(tmp_path: Path) -> None:
    root = _fake_tree(tmp_path, [r.problem_id for r in bundled_example_scope()] + ["new_task"])
    (root / "_private").mkdir()
    (root / "no_seed_dir").mkdir()

    with pytest.raises(ExampleScopeError) as excinfo:
        validate_example_scope(root=root)

    assert excinfo.value.issues == (
        ExampleScopeIssue("undocumented_example", "new_task", "example directory has no scope record"),
    )


def test_missing_example_directory_is_rejected(tmp_path: Path) -> None:
    names = [r.problem_id for r in bundled_example_scope() if r.problem_id != "sorting"]
    root = _fake_tree(tmp_path, names)

    with pytest.raises(ExampleScopeError) as excinfo:
        validate_example_scope(root=root)

    assert _reasons(excinfo) == {"missing_example_directory"}
    assert excinfo.value.issues[0].subject == "sorting"


def test_missing_examples_root_rejects_every_record(tmp_path: Path) -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        validate_example_scope(root=tmp_path / "absent")

    assert _reasons(excinfo) == {"missing_example_directory"}
    assert len(excinfo.value.issues) == len(bundled_example_scope())


def test_coverage_reports_both_directions_sorted() -> None:
    records = parse_example_scope_records([_record("hello_world"), _record("sorting")])

    with pytest.raises(ExampleScopeError) as excinfo:
        check_example_scope_coverage(records, ["zeta", "hello_world", "alpha"])

    assert [(i.code, i.subject) for i in excinfo.value.issues] == [
        ("undocumented_example", "alpha"),
        ("undocumented_example", "zeta"),
        ("missing_example_directory", "sorting"),
    ]


# ------------------------------------------------------------- tier claims


def test_smoke_record_marked_comparable_is_rejected() -> None:
    records = example_benchmark_scope_records()
    records[0] = _record("hello_world", alphaevolve_comparable=True)

    with pytest.raises(ExampleScopeError) as excinfo:
        validate_example_scope(records, root=REPO_EXAMPLES)

    assert "smoke_marked_comparable" in _reasons(excinfo)


def test_toy_record_marked_comparable_is_rejected() -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records([_record("matrix_multiplication", alphaevolve_comparable=True)])

    assert _reasons(excinfo) == {"toy_marked_comparable"}


@pytest.mark.parametrize("problem_id", sorted(QUICKSTART_FIXTURES))
@pytest.mark.parametrize("level", ["toy", "benchmark"])
def test_quickstart_fixture_cannot_be_promoted(problem_id: str, level: str) -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records([_record(problem_id, level=level)])

    assert _reasons(excinfo) == {"quickstart_not_smoke"}


def test_benchmark_record_may_declare_comparability_in_schema() -> None:
    (record,) = parse_example_scope_records(
        [_record("circle_packing", alphaevolve_comparable=True)]
    )

    assert record.alphaevolve_comparable is True


# ------------------------------------------------------------------ schema


def test_records_round_trip_through_the_parser() -> None:
    raw = example_benchmark_scope_records()

    assert parse_example_scope_records(raw) == bundled_example_scope()
    for record in raw:
        assert set(record) == RECORD_KEYS
        assert record["schema"] == EXAMPLE_BENCHMARK_SCOPE_SCHEMA
        assert record["level"] in SCOPE_LEVELS
        assert record["path"] == f"libreevolve/problems/examples/{record['problem_id']}"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"schema": "libreevolve.example_benchmark_scope.v0"}, "invalid_schema"),
        ({"problem_id": "Hello World"}, "invalid_problem_id"),
        ({"path": "../outside"}, "invalid_path"),
        ({"path": "libreevolve/problems/examples/sorting"}, "invalid_path"),
        ({"level": "paper_claim"}, "invalid_level"),
        ({"alphaevolve_comparable": "no"}, "invalid_comparable_flag"),
        ({"alphaevolve_comparable": 0}, "invalid_comparable_flag"),
        ({"current_role": " "}, "missing_current_role"),
        ({"reason": None}, "missing_reason"),
        ({"required_upgrades": []}, "invalid_required_upgrades"),
        ({"required_upgrades": ["ok", ""]}, "invalid_required_upgrades"),
        ({"required_upgrades": "one"}, "invalid_required_upgrades"),
        ({"extra": 1}, "invalid_keys"),
    ],
)
def test_schema_violations_are_rejected(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records([_record("hello_world", **overrides)])

    assert reason in _reasons(excinfo)


def test_missing_key_is_rejected() -> None:
    record = _record("workspace_math")
    del record["reason"]

    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records([record])

    assert {"invalid_keys", "missing_reason"} <= _reasons(excinfo)


@pytest.mark.parametrize("records", [[], {}, "records", None, 3])
def test_non_list_or_empty_records_are_rejected(records: object) -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records(records)

    assert _reasons(excinfo) == {"invalid_records"}


def test_non_object_record_and_duplicates_are_rejected() -> None:
    with pytest.raises(ExampleScopeError) as excinfo:
        parse_example_scope_records([_record("sorting"), _record("sorting"), "row"])

    assert _reasons(excinfo) == {"duplicate_problem_id", "invalid_record"}


def test_unknown_issue_code_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="unknown example scope issue code"):
        ExampleScopeIssue("made_up", "x", "y")
    with pytest.raises(ValueError):
        ExampleScopeError([])


# ------------------------------------------------------------- determinism


def test_digest_and_summary_are_deterministic() -> None:
    report = validate_example_scope(root=REPO_EXAMPLES)
    reversed_records = parse_example_scope_records(list(reversed(example_benchmark_scope_records())))

    assert reversed_records == report.records
    assert example_scope_digest(report.records) == example_scope_digest(reversed(report.records))
    assert len(example_scope_digest(report.records)) == 64
    first = render_example_scope_summary(report)
    assert first == render_example_scope_summary(validate_example_scope(root=REPO_EXAMPLES))
    assert "| schema | libreevolve.example_benchmark_scope.v1 |" in first
    assert "| comparable_problem_count | 0 |" in first
    assert "| hello_world | smoke | no | quickstart_end_to_end_fixture |" in first
    assert "| sorting | smoke | no | quickstart_plateau_fixture |" in first


def test_digest_changes_when_a_classification_changes() -> None:
    records = bundled_example_scope()
    raw = example_benchmark_scope_records()
    changed = copy.deepcopy(raw)
    next(r for r in changed if r["problem_id"] == "bin_packing")["level"] = "toy"

    assert example_scope_digest(parse_example_scope_records(changed)) != example_scope_digest(records)


def test_records_are_fresh_copies() -> None:
    first = example_benchmark_scope_records()
    first[0]["required_upgrades"].append("mutated")
    first[0]["level"] = "benchmark"

    assert example_benchmark_scope_records()[0] != first[0]
