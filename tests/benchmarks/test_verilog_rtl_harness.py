"""Offline arithmetic reference and indexed observation checks."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.verilog_rtl_harness import (
    ArithmeticSpec,
    _summarize_observations,
    compare_observations,
    generate_vectors,
)


def observations(vectors):
    return [(v.index, v.expected) for v in vectors.cases]


def test_roadmap_lists_offline_rtl_reference_and_future_execution():
    roadmap = (Path(__file__).resolve().parents[2] / "docs" / "roadmap.md").read_text()
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available, planned = section.split("- Planned:", 1)
    assert not any(
        line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in section.splitlines()
    )
    assert "graph_layout.py" in available
    assert "offline unsigned multiply and multiply-accumulate" in " ".join(available.split())
    assert "vector generation and result comparison" in " ".join(available.split())
    assert "simulator execution and synthesis" in " ".join(planned.split())


def test_complete_truth_table_and_reordered_observations():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    assert vectors.coverage == "exhaustive"
    assert vectors.domain_size == 16
    assert [(v.inputs, v.expected) for v in vectors.cases] == [
        ((a, b), a * b) for a in range(4) for b in range(4)
    ]
    result = compare_observations(vectors, reversed(observations(vectors)))
    assert result.passed and result.checked == 16 and result.missing == 0


@pytest.mark.parametrize(("limit", "coverage"), [(64, "exhaustive"), (48, "sampled")])
def test_shift_add_mac_rejects_missing_partial_product_offline(limit, coverage):
    vectors = generate_vectors(ArithmeticSpec("multiply_accumulate", 2, 3), max_vectors=limit)
    correct, faulty, errors = [], [], []
    for case in vectors.cases:
        a, b, addend = case.inputs
        # Exactly 24 of 64 inputs activate the omitted term, so any 48 include errors.
        if a != 0 and b >= 2:
            errors.append(case.index)
        low = a if b & 1 else 0
        high = a << 1 if b & 2 else 0
        correct.append((case.index, f"{(low + high + addend) & 7:03b}"))
        faulty.append((case.index, f"{(low + addend) & 7:03b}"))

    assert compare_observations(vectors, correct).passed
    summary = _summarize_observations(vectors, faulty, executable_lookup=lambda _: None)
    result = summary["comparison"]
    assert not result["passed"]
    assert result["coverage"] == coverage and result["checked"] == limit
    assert result["mismatched"] == len(errors) > 0
    assert result["examples"][0] == {"index": errors[0], "reason": "mismatch"}


def test_summary_reports_missing_tools_and_preserves_exhaustive_comparison():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    calls = []

    def lookup(name):
        calls.append(name)
        return None

    summary = _summarize_observations(vectors, observations(vectors), executable_lookup=lookup)
    assert calls == ["yosys", "iverilog"]
    assert summary["comparison"]["passed"]
    assert summary["comparison"]["checked"] == 16
    assert summary["comparison"]["coverage"] == "exhaustive"
    assert summary["tools"] == {
        "yosys": {"status": "unavailable"},
        "iverilog": {"status": "unavailable"},
    }


@pytest.mark.parametrize(
    ("available", "expected"),
    [
        ("yosys", {"yosys": "found", "iverilog": "unavailable"}),
        ("iverilog", {"yosys": "unavailable", "iverilog": "found"}),
        ("both", {"yosys": "found", "iverilog": "found"}),
    ],
)
def test_summary_reports_each_tool_lookup_independently(available, expected):
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    names = {"yosys", "iverilog"} if available == "both" else {available}
    summary = _summarize_observations(
        vectors,
        observations(vectors),
        executable_lookup=lambda name: f"/ignored/{name}" if name in names else None,
    )
    assert {name: value["status"] for name, value in summary["tools"].items()} == expected
    assert all(set(value) == {"status"} for value in summary["tools"].values())


def test_summary_hides_lookup_errors_and_keeps_mismatch_with_tools_found():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    data = observations(vectors)
    data[7] = (7, data[7][1] ^ 1)

    def lookup(name):
        if name == "yosys":
            raise OSError("private lookup detail")
        return "/ignored/iverilog"

    summary = _summarize_observations(vectors, data, executable_lookup=lookup)
    assert summary["tools"] == {
        "yosys": {"status": "lookup_error"},
        "iverilog": {"status": "found"},
    }
    assert summary["comparison"]["mismatched"] == 1
    assert summary["comparison"]["examples"][0] == {"index": 7, "reason": "mismatch"}
    encoded = json.dumps(summary, allow_nan=False)
    assert json.loads(encoded) == summary


def test_overflow_and_carry_are_modulo_explicit_output_width():
    multiply = generate_vectors(ArithmeticSpec("multiply", 3, 4))
    assert next(v.expected for v in multiply.cases if v.inputs == (7, 7)) == 1
    mac = generate_vectors(ArithmeticSpec("multiply_accumulate", 3, 4))
    assert next(v.expected for v in mac.cases if v.inputs == (7, 7, 7)) == 8
    assert next(v.expected for v in mac.cases if v.inputs == (3, 3, 7)) == 0


def test_single_wrong_bit_and_bounded_examples():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    data = observations(vectors)
    data[7] = (7, data[7][1] ^ 1)
    result = compare_observations(vectors, data)
    assert not result.passed and result.mismatched == 1
    assert result.examples[0].index == 7 and result.examples[0].reason == "mismatch"
    result = compare_observations(vectors, [(i, 15) for i in range(16)], max_examples=2)
    assert result.mismatched > 2 and len(result.examples) == 2


def test_missing_duplicate_unexpected_unknown_and_empty_rejected():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 4))
    data = observations(vectors)
    result = compare_observations(vectors, data[:-1] + [data[0], (99, 0)])
    assert not result.passed
    assert (result.missing, result.duplicate, result.unexpected) == (1, 1, 1)
    result = compare_observations(vectors, [])
    assert not result.passed and result.missing == 16 and result.checked == 0
    for unknown in ("00x0", "zzzz", None, True, -1, 16, "00000", "001"):
        result = compare_observations(vectors, [(0, unknown)] + data[1:])
        assert not result.passed and result.invalid == 1
    assert compare_observations(vectors, [(0, "0000")] + data[1:]).passed


def test_sampling_is_deterministic_unique_and_honest():
    spec = ArithmeticSpec("multiply_accumulate", 10, 20)
    first = generate_vectors(spec, max_vectors=40, seed=23)
    assert first == generate_vectors(spec, max_vectors=40, seed=23)
    assert first != generate_vectors(spec, max_vectors=40, seed=24)
    assert first.coverage == "sampled" and first.domain_size == 2**30
    assert len({v.inputs for v in first.cases}) == 40
    result = compare_observations(first, observations(first))
    assert result.passed and result.coverage == "sampled" and result.checked == 40
    summary = _summarize_observations(
        first, observations(first), executable_lookup=lambda _name: None
    )
    assert summary["comparison"]["coverage"] == "sampled"
    assert summary["comparison"]["checked"] == 40


@pytest.mark.parametrize("args", [
    ("divide", 2, 4), ("multiply", 0, 4), ("multiply", True, 4),
    ("multiply", 2, 0), ("multiply", 65, 4), ("multiply", 2, 129),
])
def test_invalid_spec(args):
    with pytest.raises(ValueError):
        ArithmeticSpec(*args)


@pytest.mark.parametrize("kwargs", [{"max_vectors": 0}, {"max_vectors": True}, {"seed": True}])
def test_invalid_generation_options(kwargs):
    with pytest.raises(ValueError):
        generate_vectors(ArithmeticSpec("multiply", 2, 4), **kwargs)


def test_empty_vector_set_cannot_pass_and_indices_are_strict():
    vectors = generate_vectors(ArithmeticSpec("multiply", 1, 2))
    with pytest.raises(ValueError):
        compare_observations(replace(vectors, cases=()), [])
    result = compare_observations(vectors, observations(vectors) + [(True, 0), (None, 0)])
    assert not result.passed and result.unexpected == 2


def test_exact_sampling_boundary_and_output_extension():
    vectors = generate_vectors(ArithmeticSpec("multiply", 2, 8), max_vectors=16)
    assert vectors.coverage == "exhaustive"
    assert compare_observations(vectors, [(v.index, f"{v.expected:08b}") for v in vectors.cases]).passed
    result = compare_observations(vectors, [(v.index, f"{v.expected:04b}") for v in vectors.cases])
    assert not result.passed and result.invalid == 16


@pytest.mark.parametrize("operation", ["multiply", "multiply_accumulate"])
def test_malformed_exhaustive_references_are_rejected(operation):
    vectors = generate_vectors(ArithmeticSpec(operation, 1, 2))
    cases = vectors.cases
    malformed = [
        replace(vectors, cases=cases[:-1]),
        replace(vectors, cases=cases[:-1] + (cases[0],)),
        replace(vectors, cases=cases[:-1] + (replace(cases[-1], inputs=cases[0].inputs),)),
        replace(vectors, cases=cases[:-1] + (replace(cases[-1], inputs=(2,) * len(cases[-1].inputs)),)),
        replace(vectors, domain_size=vectors.domain_size - 1),
        replace(vectors, cases=cases[:-1] + (replace(cases[-1], expected=99),)),
        replace(vectors, coverage="unknown"),
    ]
    for bad in malformed:
        with pytest.raises(ValueError):
            compare_observations(bad, observations(bad))


def test_sampled_reference_indices_and_operands_are_unique_and_valid():
    vectors = generate_vectors(ArithmeticSpec("multiply", 3, 4), max_vectors=4)
    cases = vectors.cases
    for replacement in (
        replace(cases[-1], index=cases[0].index),
        replace(cases[-1], index=True),
        replace(cases[-1], inputs=cases[0].inputs),
        replace(cases[-1], inputs=(0, True)),
    ):
        bad = replace(vectors, cases=cases[:-1] + (replacement,))
        with pytest.raises(ValueError):
            compare_observations(bad, observations(bad))
