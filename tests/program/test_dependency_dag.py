"""Offline validation of declared work dependencies."""

import random
import json
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools.dependency_dag import validate_dependencies


FIXTURE = Path(__file__).parents[1] / "fixtures/plan_manifest/valid.json"


def run_manifest(path):
    return subprocess.run(
        [sys.executable, "-m", "libreevolve.tools.dependency_dag", str(path)],
        capture_output=True,
        text=True,
    )


def test_diamond_and_disconnected_roots_have_stable_order():
    declarations = [("end", ["left", "right"]), ("right", ["root"]),
                    ("other", []), ("left", ["root"]), ("root", [])]
    result = validate_dependencies(declarations)
    assert result.valid
    assert result.order == ("other", "root", "left", "right", "end")
    assert not result.diagnostics
    assert not result.blocked
    assert validate_dependencies([]).order == ()


def test_all_errors_and_cycle_members_are_reported():
    declarations = [
        ("a", ["b", "missing", "missing"]), ("b", ["a"]),
        ("a", ["a", "b"]), ("tail", ["a"]), ("later", ["tail"]),
        ("c", ["d"]), ("d", ["c"]), ("self", ["self"]),
        ("free", []),
    ]
    result = validate_dependencies(declarations)
    assert not result.valid
    assert result.order is None
    assert [(d.code, d.items) for d in result.diagnostics] == [
        ("duplicate_id", ("a",)),
        ("repeated_edge", ("a", "b")),
        ("repeated_edge", ("a", "missing")),
        ("missing_parent", ("a", "missing")),
        ("self_reference", ("a",)),
        ("self_reference", ("self",)),
        ("cycle", ("a", "b")),
        ("cycle", ("c", "d")),
        ("cycle", ("self",)),
    ]
    assert result.blocked == ("later", "tail")
    shuffled = declarations.copy()
    random.Random(43).shuffle(shuffled)
    assert validate_dependencies([(name, list(reversed(parents))) for name, parents in shuffled]) == result


def test_long_chain_and_long_cycle_do_not_recurse():
    size = 5000
    chain = [(f"n{i:05}", [f"n{i-1:05}"] if i else []) for i in range(size)]
    result = validate_dependencies(reversed(chain))
    assert result.valid
    assert result.order == tuple(name for name, _ in chain)
    cycle = chain + [("n00000", [f"n{size-1:05}"])]
    result = validate_dependencies(cycle)
    assert not result.valid
    assert ("cycle", tuple(name for name, _ in chain)) in [(d.code, d.items) for d in result.diagnostics]
    assert not result.blocked


@pytest.mark.parametrize("declarations", [
    [("", [])], [("x", [""])], [("x", "parent")], [(1, [])], [("x", [None])],
])
def test_malformed_inputs_fail_closed(declarations):
    with pytest.raises(ValueError):
        validate_dependencies(declarations)


def test_manifest_cli_orders_fixture_blocking_relationships():
    result = run_manifest(FIXTURE)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report == {
        "valid": True,
        "diagnostics": [],
        "blocked": [],
        "order": ["alpha", "beta"],
    }


def test_manifest_cli_reports_disjoint_cycles_and_blocked_tail(tmp_path):
    plan = json.loads(FIXTURE.read_text(encoding="utf-8"))
    plan["nodes"] = ["a", "b", "c", "d", "tail", "free"]
    plan["edges"] = [
        {"kind": "blocks", "source": "a", "target": "b"},
        {"kind": "blocks", "source": "b", "target": "a"},
        {"kind": "blocks", "source": "c", "target": "d"},
        {"kind": "blocks", "source": "d", "target": "c"},
        {"kind": "blocks", "source": "b", "target": "tail"},
    ]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")

    result = run_manifest(path)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "valid": False,
        "diagnostics": [
            {"code": "cycle", "items": ["a", "b"]},
            {"code": "cycle", "items": ["c", "d"]},
        ],
        "blocked": ["tail"],
        "order": None,
    }


def test_manifest_cli_output_is_independent_of_row_order(tmp_path):
    plan = json.loads(FIXTURE.read_text(encoding="utf-8"))
    plan["nodes"] += ["gamma", "delta"]
    plan["edges"] += [
        {"kind": "blocks", "source": "beta", "target": "gamma"},
        {"kind": "parent", "source": "gamma", "target": "delta"},
    ]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    expected = run_manifest(path)
    assert expected.returncode == 0, expected.stderr

    random.Random(43).shuffle(plan["nodes"])
    random.Random(44).shuffle(plan["edges"])
    path.write_text(json.dumps(plan), encoding="utf-8")
    shuffled = run_manifest(path)
    assert shuffled.returncode == expected.returncode
    assert shuffled.stdout == expected.stdout
    assert shuffled.stderr == expected.stderr


@pytest.mark.parametrize(
    "contents", ["{", '{"fields": [], "fields": [], "nodes": [], "views": [], "edges": []}']
)
def test_manifest_cli_rejects_malformed_input_without_success_output(tmp_path, contents):
    path = tmp_path / "bad.json"
    path.write_text(contents, encoding="utf-8")
    result = run_manifest(path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "invalid plan\n"


def test_manifest_cli_rejects_unreadable_input_without_success_output(tmp_path):
    result = run_manifest(tmp_path / "missing.json")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "invalid plan\n"


@pytest.mark.parametrize("contents", ["[" * 10000, '{"x":' * 10000 + "0" + "}" * 10000])
def test_manifest_cli_rejects_excessively_nested_json(tmp_path, contents):
    path = tmp_path / "deep.json"
    path.write_text(contents, encoding="utf-8")
    result = run_manifest(path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "invalid plan\n"
