"""Dispatch reservations must be complete and consistent before charging."""
from __future__ import annotations

import json
import shutil

import pytest

from libreevolve.core.evolve_resume import (
    EvolveDispatchIntentLog,
    EvolveResumeError,
    dispatch_intent_path,
    load_dispatch_intent_charges,
    load_evolve_resume_bundle,
)
from tests.core.test_evolve_resume import _interrupted


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    _, run = _interrupted(
        tmp_path_factory.mktemp("intent-source"), "source",
        proposals_per_generation=3, interrupt_at=4,
    )
    return run


@pytest.fixture
def writer_log(tmp_path, source):
    run = shutil.copytree(source, tmp_path / "copy")
    (run / "manifest.json").unlink()
    writer = EvolveDispatchIntentLog(run)
    writer.record_llm_request(step=0, role="mutation", reserved_calls=1)
    writer.reset()
    writer.record_llm_request(step=3, role="mutation", reserved_calls=2)
    assert writer.wrap_evaluate(lambda: "evaluated")() == "evaluated"
    return run


def _rows(run):
    return [json.loads(line) for line in dispatch_intent_path(run).read_text().splitlines()]


def _write(run, rows):
    dispatch_intent_path(run).write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_writer_reset_and_torn_tail_are_read_by_both(writer_log):
    path = dispatch_intent_path(writer_log)
    assert [row["sequence"] for row in _rows(writer_log)] == [2, 3]
    with path.open("a") as stream:
        stream.write('{"sequence":')
    expected = {"evaluations": 1, "llm_calls": 2, "llm_provider_attempts": 2}
    assert load_dispatch_intent_charges(path) == expected
    assert load_evolve_resume_bundle(writer_log).uncertain_charges == expected


@pytest.mark.parametrize("damage", [
    "missing_kind", "unknown_kind", "missing_step", "negative_step", "bool_step",
    "missing_role", "invalid_role", "missing_calls", "missing_attempts", "zero_calls",
    "unequal_counts", "bool_calls", "request_evaluation", "missing_evaluation",
    "zero_evaluation", "multiple_evaluations", "bool_evaluation", "evaluation_calls",
    "missing_sequence", "zero_sequence", "bool_sequence", "duplicate_sequence",
    "gap_sequence", "reverse_sequence", "duplicate_row", "duplicate_key", "extra_field",
])
def test_corrupt_complete_rows_are_refused_without_writes(writer_log, damage):
    path = dispatch_intent_path(writer_log)
    rows = _rows(writer_log)
    request, evaluation = rows
    if damage.startswith("missing_"):
        field = damage.removeprefix("missing_")
        target = evaluation if field == "evaluation" else request
        field = {"calls": "llm_calls", "attempts": "llm_provider_attempts",
                 "evaluation": "evaluations"}.get(field, field)
        del target[field]
    elif damage == "unknown_kind": request["kind"] = "future"
    elif damage == "negative_step": request["step"] = -1
    elif damage == "bool_step": request["step"] = True
    elif damage == "invalid_role": request["role"] = " "
    elif damage == "zero_calls": request["llm_calls"] = request["llm_provider_attempts"] = 0
    elif damage == "unequal_counts": request["llm_provider_attempts"] = 1
    elif damage == "bool_calls": request["llm_calls"] = True
    elif damage == "request_evaluation": request["evaluations"] = 1
    elif damage == "zero_evaluation": evaluation["evaluations"] = 0
    elif damage == "multiple_evaluations": evaluation["evaluations"] = 2
    elif damage == "bool_evaluation": evaluation["evaluations"] = True
    elif damage == "evaluation_calls": evaluation["llm_calls"] = 1
    elif damage == "zero_sequence": request["sequence"] = 0
    elif damage == "bool_sequence": request["sequence"] = True
    elif damage == "duplicate_sequence": evaluation["sequence"] = request["sequence"]
    elif damage == "gap_sequence": evaluation["sequence"] += 1
    elif damage == "reverse_sequence": rows.reverse()
    elif damage == "duplicate_row": rows.append(evaluation.copy())
    elif damage == "extra_field": request["extra"] = 1
    _write(writer_log, rows)
    if damage == "duplicate_key":
        content = path.read_text()
        path.write_text(content.replace('"kind": "llm_request"',
                                        '"kind": "llm_request", "kind": "llm_request"'))
    before = {p: p.read_bytes() for p in writer_log.rglob("*") if p.is_file()}
    for read in (lambda: load_dispatch_intent_charges(path),
                 lambda: load_evolve_resume_bundle(writer_log)):
        with pytest.raises(EvolveResumeError) as error:
            read()
        assert error.value.code == "intent_log_corrupt"
        assert before == {p: p.read_bytes() for p in writer_log.rglob("*") if p.is_file()}
