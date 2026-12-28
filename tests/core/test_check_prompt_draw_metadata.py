"""Offline checks for the integrity of recorded prompt draws."""

import random

import pytest

from libreevolve.core.prompt import validate_prompt_format_options
from libreevolve.core.prompt_variants import (
    PromptVariantError,
    replay_prompt_alternative_selections,
    resolve_prompt_alternative_sources,
    verify_selection_record,
)


@pytest.fixture(params=["inline", "file"])
def draw(request, tmp_path):
    if request.param == "file":
        (tmp_path / "choice.txt").write_text("chosen", encoding="utf-8")
        chosen = {"path": "choice.txt", "weight": 1}
    else:
        chosen = {"text": "chosen", "weight": 1}
    declared = {"tone": [chosen, {"text": "never", "weight": 0}]}
    options = validate_prompt_format_options(resolve_prompt_alternative_sources(declared, tmp_path))
    record = replay_prompt_alternative_selections(
        "[[prompt:tone]] and [[prompt:tone]]", options, random.Random(4), draws=1
    )[0][0]
    return options, record


def test_repeated_marker_record_is_valid(draw):
    options, record = draw
    assert record["occurrences"] == 2
    assert record["alternative_count"] == 2
    assert record["choice_index"] == 0
    assert record["weight"] == record["probability"] == 1
    verify_selection_record(record, options)
    # The verifier has no template, so any positive occurrence count is acceptable.
    verify_selection_record({**record, "occurrences": 1}, options)


@pytest.mark.parametrize(
    "field,value",
    [
        ("alternative_count", True), ("alternative_count", 2.0),
        ("alternative_count", 1), ("alternative_count", None),
        ("occurrences", True), ("occurrences", 2.0),
        ("occurrences", 0), ("occurrences", -1), ("occurrences", None),
        ("weight", True), ("weight", "1"), ("weight", 0),
        ("weight", float("nan")), ("weight", float("inf")), ("weight", 10**400),
        ("probability", True), ("probability", "1"), ("probability", 0),
        ("probability", float("nan")), ("probability", float("inf")),
        ("probability", 10**400),
        ("choice_index", True), ("choice_index", 1), ("choice_index", 2),
        ("weight_source", "policy"), ("text_sha256", "0" * 64),
        ("source_path", "wrong"), ("source_sha256", "0" * 64),
    ],
)
def test_each_tampered_field_is_rejected(draw, field, value):
    options, record = draw
    with pytest.raises(PromptVariantError):
        verify_selection_record({**record, field: value}, options)


@pytest.mark.parametrize("field", ["alternative_count", "occurrences", "weight", "probability"])
def test_missing_fields_are_rejected(draw, field):
    options, record = draw
    del record[field]
    with pytest.raises(PromptVariantError):
        verify_selection_record(record, options)


def test_out_of_range_declared_weight_is_translated(draw):
    options, record = draw
    options["tone"][0]["weight"] = 10**400
    with pytest.raises(PromptVariantError):
        verify_selection_record(record, options)
