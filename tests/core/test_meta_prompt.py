"""Offline tests for prompt mutation parsing and PromptDatabase.mutate (issue #246)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.core.meta_prompt import (
    PROMPT_ID_SCHEME_MUTATION,
    PROMPT_ID_SCHEME_OPAQUE,
    PROMPT_ID_SCHEME_SEED,
    PROMPT_MUTATION_RESPONSE_SCHEMA,
    PromptDatabase,
    PromptMutationResponseError,
    PromptProgram,
    parse_prompt_mutation_response,
    prompt_id_scheme,
)
from libreevolve.core.prompt import (
    DEFAULT_TEMPLATE,
    PromptTemplateError,
    prompt_context_policy_sha256,
    prompt_template_fields,
    validate_prompt_context_policy,
)

# Synthetic, never-real token used to prove redaction.
FAKE_SECRET = "sk-proj_" + "c" * 32  # pragma: allowlist secret


def _by_id(db: PromptDatabase, prompt_id: str) -> PromptProgram:
    return next(program for program in db.all() if program.id == prompt_id)


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# -- parse_prompt_mutation_response -------------------------------------------


def test_plain_text_response_is_returned_verbatim_and_inherits_policy():
    response = " \nTask: {task}\n "

    template, policy, metadata = parse_prompt_mutation_response(
        response,
        parent_context_policy={"disabled_sections": ["context"]},
    )

    assert template == response
    assert policy["disabled_sections"] == ["context"]
    assert metadata == {
        "schema": PROMPT_MUTATION_RESPONSE_SCHEMA,
        "format": "template_text",
        "context_policy_source": "inherited_parent_policy",
        "context_policy_sha256": prompt_context_policy_sha256(policy),
    }


def test_json_response_with_context_policy():
    response = json.dumps(
        {
            "schema": PROMPT_MUTATION_RESPONSE_SCHEMA,
            "template": "Task: {task}\n{parent_code}",
            "context_policy": {
                "disabled_sections": ["parent_feedback"],
                "section_priorities": {"extra_context": 1},
            },
        }
    )

    template, policy, metadata = parse_prompt_mutation_response(
        response, parent_context_policy={"disabled_sections": ["context"]}
    )

    assert template == "Task: {task}\n{parent_code}"
    assert policy == validate_prompt_context_policy(
        {
            "disabled_sections": ["parent_feedback"],
            "section_priorities": {"extra_context": 1},
        }
    )
    assert metadata["format"] == "json_object"
    assert metadata["context_policy_source"] == "mutation_response"


def test_json_response_without_policy_inherits_parent_policy():
    template, policy, metadata = parse_prompt_mutation_response(
        json.dumps({"template": "Task: {task}"}),
        parent_context_policy={"disabled_sections": ["context"]},
    )

    assert template == "Task: {task}"
    assert policy["disabled_sections"] == ["context"]
    assert metadata["context_policy_source"] == "inherited_parent_policy"


def test_parsing_is_deterministic_across_key_order():
    a = json.dumps({"template": "Task: {task}", "context_policy": {"disabled_sections": ["context"]}})
    b = json.dumps({"context_policy": {"disabled_sections": ["context"]}, "template": "Task: {task}"})

    assert parse_prompt_mutation_response(a) == parse_prompt_mutation_response(b)


def test_leading_brace_is_always_a_json_boundary():
    with pytest.raises(PromptMutationResponseError, match="malformed prompt mutation JSON") as info:
        parse_prompt_mutation_response("{task}")

    assert info.value.code == "malformed_json"


@pytest.mark.parametrize(
    ("response", "code", "message"),
    [
        (None, "empty_response", "non-empty text"),
        ("", "empty_response", "non-empty text"),
        ("   \n", "empty_response", "non-empty text"),
        ("{", "malformed_json", "malformed prompt mutation JSON"),
        ("Task without placeholder", "invalid_template", "missing required"),
        ("Task: {unknown}", "invalid_template", "unknown prompt template field"),
        (json.dumps([]), "invalid_template", "missing required"),
        (
            json.dumps({"template": "Task: {task}", "unsupported": True}),
            "unsupported_fields",
            "unsupported fields",
        ),
        (
            json.dumps({"schema": "other.v1", "template": "Task: {task}"}),
            "unsupported_schema",
            "JSON.schema must be",
        ),
        (
            json.dumps({"schema": PROMPT_MUTATION_RESPONSE_SCHEMA}),
            "missing_template",
            "must be text",
        ),
        (json.dumps({"template": 7}), "missing_template", "must be text"),
        (
            json.dumps({"template": "Task: {task:.2f}"}),
            "invalid_template",
            "format spec",
        ),
        (
            json.dumps({"template": "Task: {task}", "context_policy": {"unsupported": True}}),
            "invalid_context_policy",
            "unsupported fields",
        ),
        (
            '{"template": "Task: {task}", "template": "Other: {task}"}',
            "duplicate_field",
            "repeats field",
        ),
    ],
)
def test_malformed_responses_raise_typed_errors(response, code, message):
    with pytest.raises(PromptMutationResponseError, match=message) as info:
        parse_prompt_mutation_response(response)

    assert info.value.code == code
    assert isinstance(info.value, PromptTemplateError)


def test_trailing_data_after_json_object_is_malformed():
    with pytest.raises(PromptMutationResponseError) as info:
        parse_prompt_mutation_response('{"template": "Task: {task}"} []')
    assert info.value.code == "malformed_json"


def test_invalid_parent_policy_is_a_typed_error():
    with pytest.raises(PromptMutationResponseError) as info:
        parse_prompt_mutation_response(
            "Task: {task}", parent_context_policy={"unsupported": True}
        )
    assert info.value.code == "invalid_context_policy"


# -- PromptDatabase.mutate ----------------------------------------------------


def test_mutate_records_lineage_and_deterministic_ids(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()

    first = db.mutate(parent.id, "a {task} plus", generation=1)
    second = db.mutate(parent.id, "a {task} plus", generation=1)

    assert first is not None and second is not None
    assert first.parent_id == parent.id
    assert first.generation == 1
    assert first.metadata == {"source": "mutation"}
    assert first.id.startswith("prompt-mut-1-0-")
    assert second.id.startswith("prompt-mut-1-1-")
    assert prompt_id_scheme(first.id) == PROMPT_ID_SCHEME_MUTATION
    assert prompt_id_scheme(parent.id) == PROMPT_ID_SCHEME_SEED
    assert prompt_id_scheme("prompt-mut-01-0-" + "0" * 16) == PROMPT_ID_SCHEME_OPAQUE

    other = PromptDatabase(tmp_path / "replay", templates=["a {task}"])
    other_parent = other.select()
    assert other.mutate(other_parent.id, "a {task} plus", generation=1).id == first.id


def test_mutate_inherits_or_overrides_context_policy(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()

    inherited = db.mutate(parent.id, "b {task}", generation=1)
    overridden = db.mutate(
        parent.id,
        "c {task}",
        generation=1,
        context_policy={"disabled_sections": ["context"]},
    )

    assert inherited.context_policy == validate_prompt_context_policy(parent.context_policy)
    assert overridden.context_policy["disabled_sections"] == ["context"]


def test_mutate_may_add_placeholders(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    child = db.mutate(db.select().id, "b {task} {parent_code}", generation=3)

    assert prompt_template_fields(child.template) == {"task", "parent_code"}


def test_mutated_child_survives_history_replay(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    child = db.mutate(db.select().id, "b {task}", generation=2)

    restored = PromptDatabase(tmp_path)

    assert [program.id for program in restored.all()][-1] == child.id
    assert _by_id(restored, child.id).parent_id == child.parent_id


def test_invalid_mutation_is_quarantined_and_penalizes_parent(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()

    assert db.mutate(parent.id, "bad {unknown}", generation=3) is None

    assert len(db.all()) == 1
    penalized = _by_id(db, parent.id)
    assert penalized.uses == 1
    assert penalized.mean_reward == 0.0
    assert penalized.metadata["last_prompt_penalty"] == {
        "reason": "invalid_mutation",
        "generation": 3,
        "mode": "absolute",
        "raw": 0.0,
        "normalized": 0.0,
        "bounds": [0.0, 1.0],
        "error": "unknown prompt template field 'unknown'",
    }
    [reject] = _lines(tmp_path / "prompt_history_invalid.jsonl")
    assert reject["event"] == "reject"
    assert reject["parent_id"] == parent.id
    assert reject["template"] == "bad {unknown}"
    assert reject["template_sha256"] == hashlib.sha256(b"bad {unknown}").hexdigest()
    assert reject["template_redacted"] is False
    assert reject["template_truncated"] is False
    assert [row["event"] for row in _lines(tmp_path / "prompt_history.jsonl")] == [
        "add",
        "penalty",
    ]


def test_invalid_mutation_penalty_survives_replay(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()
    db.mutate(parent.id, "bad {unknown}", generation=2)

    restored = _by_id(PromptDatabase(tmp_path), parent.id)

    assert restored.uses == 1
    assert restored.metadata["rejected_prompt_mutations"] == [
        {"generation": 2, "error": "unknown prompt template field 'unknown'"}
    ]


def test_rejected_template_is_redacted_and_bounded(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    template = f"Task: {{unknown}} {FAKE_SECRET} " + "X" * 1200

    assert db.mutate(db.select().id, template, generation=5) is None

    text = (tmp_path / "prompt_history_invalid.jsonl").read_text(encoding="utf-8")
    assert FAKE_SECRET not in text
    reject = json.loads(text.splitlines()[0])
    assert reject["template"].startswith("Task: {unknown} [REDACTED]")
    assert reject["template"].endswith("...<truncated>")
    assert len(reject["template"]) <= 500
    assert reject["template_raw_chars"] == len(template)
    assert reject["template_redacted"] is True
    assert reject["template_truncated"] is True


def test_mutation_dropping_parent_placeholders_is_rejected(tmp_path):
    db = PromptDatabase(tmp_path, templates=[DEFAULT_TEMPLATE])

    assert db.mutate(db.select().id, "Task only: {task}", generation=4) is None

    [reject] = _lines(tmp_path / "prompt_history_invalid.jsonl")
    assert "dropped parent placeholders" in reject["error"]
    assert "parent_code" in reject["error"]


def test_unserializable_rejection_metadata_leaves_parent_unchanged(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()

    with pytest.raises(StrictJsonlError):
        db.mutate(parent.id, "bad {unknown}", generation=1, metadata={"bad": {1, 2}})

    unchanged = _by_id(db, parent.id)
    assert unchanged.uses == 0
    assert "last_prompt_penalty" not in unchanged.metadata
    assert [row["event"] for row in _lines(tmp_path / "prompt_history.jsonl")] == ["add"]


def test_penalty_write_failure_rolls_back_parent(tmp_path, monkeypatch):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()

    def fail_write(_event, _program):
        raise OSError("simulated penalty write failure")

    monkeypatch.setattr(db, "_write", fail_write)

    with pytest.raises(OSError, match="simulated penalty write failure"):
        db.mutate(parent.id, "bad {unknown}", generation=1)

    restored = _by_id(db, parent.id)
    assert restored.uses == 0
    assert restored.reward_sum == 0.0
    assert "last_prompt_penalty" not in restored.metadata


def test_mutate_unknown_parent_is_rejected(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])

    with pytest.raises(StrictJsonlError, match="Unknown prompt program id for prompt mutate"):
        db.mutate("missing", "b {task}", generation=1)


@pytest.mark.parametrize("generation", [-1, True, "1"])
def test_mutate_rejects_invalid_generation(tmp_path, generation):
    db = PromptDatabase(tmp_path, templates=["a {task}"])

    with pytest.raises(ValueError, match="generation"):
        db.mutate(db.select().id, "b {task}", generation=generation)


def test_parse_then_mutate_round_trip(tmp_path):
    db = PromptDatabase(tmp_path, templates=["a {task}"])
    parent = db.select()
    template, policy, _ = parse_prompt_mutation_response(
        json.dumps({"template": "b {task}", "context_policy": {"disabled_sections": ["context"]}}),
        parent_context_policy=parent.context_policy,
    )

    child = db.mutate(parent.id, template, generation=1, context_policy=policy)

    assert child.template == "b {task}"
    assert child.context_policy == policy
