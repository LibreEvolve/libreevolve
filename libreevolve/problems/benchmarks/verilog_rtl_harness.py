"""Deterministic unsigned arithmetic vectors and offline result comparison.

All operands, including the MAC addend, have ``input_width`` bits. Results
are reduced modulo 2**output_width, as for an unsigned RTL output port.
Sampling establishes coverage only for the generated cases, not equivalence
across the full domain. No simulator or synthesis tools are invoked here.
"""

from dataclasses import asdict, dataclass
from itertools import product
from random import Random
import shutil
from typing import Callable, Iterable

_MAX_VECTORS = 65536


@dataclass(frozen=True)
class ArithmeticSpec:
    operation: str
    input_width: int
    output_width: int

    def __post_init__(self) -> None:
        if self.operation not in ("multiply", "multiply_accumulate"):
            raise ValueError("unsupported operation")
        if type(self.input_width) is not int or not 1 <= self.input_width <= 64:
            raise ValueError("input width must be an integer from 1 to 64")
        if type(self.output_width) is not int or not 1 <= self.output_width <= 128:
            raise ValueError("output width must be an integer from 1 to 128")


@dataclass(frozen=True)
class Vector:
    index: int
    inputs: tuple[int, ...]
    expected: int


@dataclass(frozen=True)
class VectorSet:
    spec: ArithmeticSpec
    cases: tuple[Vector, ...]
    domain_size: int
    coverage: str


def generate_vectors(spec: ArithmeticSpec, *, max_vectors: int = 4096, seed: int = 0) -> VectorSet:
    """Enumerate the domain when bounded; otherwise draw unique seeded samples."""
    if not isinstance(spec, ArithmeticSpec):
        raise ValueError("spec must be an ArithmeticSpec")
    if type(max_vectors) is not int or not 1 <= max_vectors <= _MAX_VECTORS:
        raise ValueError("max_vectors must be from 1 to 65536")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    arity = 2 if spec.operation == "multiply" else 3
    domain_size = 1 << (spec.input_width * arity)
    if domain_size <= max_vectors:
        inputs = product(range(1 << spec.input_width), repeat=arity)
        coverage = "exhaustive"
    else:
        # Sampling integer encodings avoids building the potentially huge domain.
        # A sparse partial Fisher-Yates shuffle guarantees termination and uniqueness.
        rng = Random(seed)
        swaps: dict[int, int] = {}
        selected = []
        for i in range(max_vectors):
            j = rng.randrange(i, domain_size)
            selected.append(swaps.get(j, j))
            swaps[j] = swaps.get(i, i)
        mask = (1 << spec.input_width) - 1
        inputs = (tuple((value >> (spec.input_width * shift)) & mask
                        for shift in reversed(range(arity))) for value in selected)
        coverage = "sampled"
    output_mask = (1 << spec.output_width) - 1
    cases = []
    for index, operands in enumerate(inputs):
        value = operands[0] * operands[1]
        if arity == 3:
            value += operands[2]
        cases.append(Vector(index, operands, value & output_mask))
    return VectorSet(spec, tuple(cases), domain_size, coverage)


@dataclass(frozen=True)
class MismatchExample:
    index: int | None
    reason: str


@dataclass(frozen=True)
class Comparison:
    passed: bool
    coverage: str
    domain_size: int
    total: int
    checked: int
    missing: int
    duplicate: int
    unexpected: int
    invalid: int
    mismatched: int
    examples: tuple[MismatchExample, ...]


def _validate_vectors(vectors: VectorSet) -> None:
    """Reject inconsistent references before using their coverage claims."""
    if not isinstance(vectors, VectorSet) or not isinstance(vectors.spec, ArithmeticSpec):
        raise ValueError("invalid vector set or spec")
    spec = vectors.spec
    arity = 2 if spec.operation == "multiply" else 3
    domain_size = 1 << (spec.input_width * arity)
    if (type(vectors.domain_size) is not int or vectors.domain_size != domain_size
            or vectors.coverage not in ("exhaustive", "sampled")
            or not vectors.cases):
        raise ValueError("invalid reference coverage")
    if (vectors.coverage == "exhaustive" and len(vectors.cases) != domain_size
            or vectors.coverage == "sampled" and len(vectors.cases) >= domain_size):
        raise ValueError("reference case count does not match coverage")

    indices: set[int] = set()
    inputs: set[tuple[int, ...]] = set()
    for case in vectors.cases:
        if (not isinstance(case, Vector) or type(case.index) is not int or case.index < 0
                or case.index in indices or not isinstance(case.inputs, tuple)
                or len(case.inputs) != arity
                or any(type(value) is not int or not 0 <= value < (1 << spec.input_width)
                       for value in case.inputs)
                or case.inputs in inputs):
            raise ValueError("invalid or duplicate reference case")
        result = case.inputs[0] * case.inputs[1]
        if arity == 3:
            result += case.inputs[2]
        if type(case.expected) is not int or case.expected != result & ((1 << spec.output_width) - 1):
            raise ValueError("invalid reference result")
        indices.add(case.index)
        inputs.add(case.inputs)


def compare_observations(
    vectors: VectorSet, observations: Iterable[tuple[int, object]], *, max_examples: int = 5
) -> Comparison:
    """Compare indexed integers or exact-width binary strings, in any order.

    Counts of duplicate/unexpected/invalid rows are occurrence counts; missing
    counts vector indices never observed. Checked counts unique, valid values
    compared. A duplicate fails even if its first occurrence matched.
    Invalid or inconsistent reference sets raise ValueError.
    """
    if type(max_examples) is not int or not 0 <= max_examples <= _MAX_VECTORS:
        raise ValueError("invalid max_examples")
    _validate_vectors(vectors)
    expected = {case.index: case.expected for case in vectors.cases}
    seen: set[int] = set()
    examples: list[MismatchExample] = []
    checked = duplicate = unexpected = invalid = mismatched = 0

    def example(index: int | None, reason: str) -> None:
        if len(examples) < max_examples:
            examples.append(MismatchExample(index, reason))

    for row in observations:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            invalid += 1
            example(None, "invalid observation")
            continue
        index, value = row
        if type(index) is not int or index not in expected:
            unexpected += 1
            example(index if type(index) is int else None, "unexpected index")
            continue
        if index in seen:
            duplicate += 1
            example(index, "duplicate index")
            continue
        seen.add(index)
        width = vectors.spec.output_width
        if isinstance(value, str) and len(value) == width and set(value) <= {"0", "1"}:
            value = int(value, 2)
        if type(value) is not int or not 0 <= value < (1 << width):
            invalid += 1
            example(index, "invalid value or width")
            continue
        checked += 1
        if value != expected[index]:
            mismatched += 1
            example(index, "mismatch")
    missing_indices = expected.keys() - seen
    for index in sorted(missing_indices):
        example(index, "missing index")
    missing = len(missing_indices)
    passed = bool(expected) and not (missing or duplicate or unexpected or invalid or mismatched)
    return Comparison(passed, vectors.coverage, vectors.domain_size, len(expected), checked,
                      missing, duplicate, unexpected, invalid, mismatched, tuple(examples))


def _summarize_observations(
    vectors: VectorSet,
    observations: Iterable[tuple[int, object]],
    *,
    max_examples: int = 5,
    executable_lookup: Callable[[str], str | None] = shutil.which,
) -> dict[str, object]:
    """Return one comparison and offline availability statuses for optional tools.

    Discovery only reports whether a name resolves on this host. It does not
    establish tool execution, RTL equivalence, or synthesis results.
    """
    comparison = compare_observations(vectors, observations, max_examples=max_examples)
    tools: dict[str, dict[str, str]] = {}
    for name in ("yosys", "iverilog"):
        try:
            status = "found" if executable_lookup(name) else "unavailable"
        except OSError:
            status = "lookup_error"
        tools[name] = {"status": status}
    comparison_record = asdict(comparison)
    comparison_record["examples"] = [asdict(example) for example in comparison.examples]
    return {"comparison": comparison_record, "tools": tools}
