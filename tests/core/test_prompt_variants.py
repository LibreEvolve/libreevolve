"""Offline tests for declared stochastic prompt-alternative distributions (#321).

Every prompt here is rendered locally using seeded or scripted draws.
"""

from __future__ import annotations

import hashlib
import math
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.core.config import ConfigError
from libreevolve.core.controller_checkpoint import restore_rng_state, serialize_rng_state
from libreevolve.core.prompt import (
    PromptSampler,
    PromptTemplateError,
    render_prompt_format_options,
    validate_prompt_format_options,
)
from libreevolve.core.prompt_variants import (
    PROMPT_ALTERNATIVE_SELECTION_SCHEMA,
    PromptVariantError,
    choice_frequencies,
    load_prompt_alternative_file,
    normalized_probabilities,
    replay_prompt_alternative_selections,
    resolve_prompt_alternative_sources,
    validate_alternative_weights,
    verify_selection_record,
    weighted_choice_index,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

_PLAIN = "Task: {task}\nParent:\n{parent_code}\n{mutation_instructions}"
_MARKED = "[[prompt:tone]]\nTask: {task}\n[[prompt:style]]\n{parent_code}\n[[prompt:tone]]"
_OPTIONS = {
    "tone": [
        {"text": "Be terse.", "weight": 3},
        {"text": "Be thorough.", "weight": 1},
        {"text": "Never drawn.", "weight": 0},
    ],
    "style": ["Prefer loops.", "Prefer recursion."],
}


def _problem(tmp: Path = Path(".")) -> Problem:
    return Problem(
        name="prompt-variants",
        task_description="Improve solve().",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=tmp,
    )


def _parent() -> Program:
    return Program(id="parent", code="x = 1\n", fitness=0.25, metrics={"score": 0.25})


class _ScriptedRandom(random.Random):
    def __init__(self, *draws: float) -> None:
        super().__init__(0)
        self._draws = iter(draws)
        self.draw_count = 0

    def random(self) -> float:
        draw = next(self._draws)
        self.draw_count += 1
        return draw


# -- weight validation --------------------------------------------------------


@pytest.mark.parametrize(
    "weights, message",
    [
        ([1.0, math.nan], "finite non-negative"),
        ([1.0, math.inf], "finite non-negative"),
        ([1.0, -0.5], "finite non-negative"),
        ([True, 1.0], "finite non-negative"),
        (["1", 1.0], "finite non-negative"),
        ([0, 0.0], "must not all be zero"),
        ([1.7e308, 1.7e308], "finite sum"),
        ([], "non-empty"),
    ],
)
def test_weights_are_validated_strictly(weights, message):
    with pytest.raises(PromptVariantError, match=message):
        validate_alternative_weights("w", weights)


def test_declared_options_reject_all_zero_and_negative_weights():
    with pytest.raises(PromptTemplateError, match="must not all be zero"):
        validate_prompt_format_options({"tone": [{"text": "a", "weight": 0}]})
    with pytest.raises(PromptTemplateError, match="finite non-negative"):
        validate_prompt_format_options({"tone": [{"text": "a", "weight": -1}]})
    with pytest.raises(PromptTemplateError, match="finite non-negative"):
        validate_prompt_format_options({"tone": [{"text": "a", "weight": float("nan")}]})


def test_zero_weight_alternative_is_declared_but_never_drawn():
    rng = random.Random(7)
    picks = {weighted_choice_index([0.0, 2.0, 0.0], rng) for _ in range(500)}
    assert picks == {1}
    # Float-rounding fallback still lands on the last positive weight.
    class _AlmostOne(random.Random):
        def random(self) -> float:
            return 1.0

    assert weighted_choice_index([1.0, 1.0, 0.0], _AlmostOne()) == 1


def test_probabilities_are_normalized():
    assert normalized_probabilities([3, 1, 0]) == (0.75, 0.25, 0.0)


@pytest.mark.parametrize(
    "draw, expected_index",
    [(0.0, 0), (0.3, 0), (math.nextafter(0.5, 0.0), 0), (0.5, 2), (0.7, 2)],
)
def test_subnormal_weight_total_selection_matches_probability(draw, expected_index):
    weights = [5e-324, 0.0, 5e-324]
    rng = _ScriptedRandom(draw)

    assert normalized_probabilities(weights) == (0.5, 0.0, 0.5)
    assert weighted_choice_index(weights, rng) == expected_index
    assert rng.draw_count == 1


# -- seeded reproducibility ---------------------------------------------------


def test_fixed_seed_reproduces_exact_frequencies_and_provenance():
    options = validate_prompt_format_options(_OPTIONS)
    first = replay_prompt_alternative_selections(
        _MARKED, options, random.Random(1234), draws=2000
    )
    second = replay_prompt_alternative_selections(
        _MARKED, options, random.Random(1234), draws=2000
    )
    assert first == second
    freq = choice_frequencies(first)
    assert freq == choice_frequencies(second)
    assert 2 not in freq["tone"]
    assert sum(freq["tone"].values()) == 2000
    # Frequencies track the normalized weights (0.75 / 0.25) closely.
    assert abs(freq["tone"][0] / 2000 - 0.75) < 0.04
    assert abs(freq["style"][0] / 2000 - 0.5) < 0.04
    record = first[0][0]
    assert record["name"] == "tone"
    assert record["occurrences"] == 2
    assert record["alternative_count"] == 3
    assert record["probability"] in (0.75, 0.25)
    for draw in first[:50]:
        for selection in draw:
            verify_selection_record(selection, options)

    different = replay_prompt_alternative_selections(
        _MARKED, options, random.Random(4321), draws=2000
    )
    assert different != first


def test_render_matches_replay_from_the_same_seed():
    options = validate_prompt_format_options(_OPTIONS)
    rng = random.Random(99)
    rendered = [render_prompt_format_options(_MARKED, options, rng) for _ in range(40)]
    replayed = replay_prompt_alternative_selections(
        _MARKED, options, random.Random(99), draws=40
    )
    assert [meta["selections"] for _, meta in rendered] == replayed
    text, meta = rendered[0]
    assert meta["selection_schema"] == PROMPT_ALTERNATIVE_SELECTION_SCHEMA
    assert "[[prompt:" not in text
    # Reuse by marker name: both tone markers render the same alternative.
    assert text.splitlines()[0] == text.splitlines()[-1]


def test_subnormal_weight_render_matches_scripted_replay():
    template = "[[prompt:tone]]\n[[prompt:style]]\n[[prompt:tone]]"
    options = validate_prompt_format_options({
        "tone": [
            {"text": "First.", "weight": 5e-324},
            {"text": "Never drawn.", "weight": 0.0},
            {"text": "Last.", "weight": 5e-324},
        ],
        "style": ["Prefer loops.", "Prefer recursion."],
    })
    draws = (0.3, 0.7, 0.5, 0.3, 0.7, 0.3)
    render_rng = _ScriptedRandom(*draws)
    replay_rng = _ScriptedRandom(*draws)

    rendered = [render_prompt_format_options(template, options, render_rng) for _ in range(3)]
    replayed = replay_prompt_alternative_selections(template, options, replay_rng, draws=3)

    assert render_rng.draw_count == replay_rng.draw_count == len(draws)
    assert [meta["selections"] for _, meta in rendered] == replayed
    assert [text for text, _ in rendered] == [
        "First.\nPrefer recursion.\nFirst.",
        "Last.\nPrefer loops.\nLast.",
        "Last.\nPrefer loops.\nLast.",
    ]
    assert [option["weight"] for option in options["tone"]] == [5e-324, 0.0, 5e-324]
    tone_records = [selections[0] for selections in replayed]
    assert [record["choice_index"] for record in tone_records] == [0, 2, 2]
    for record in tone_records:
        assert record["weight"] == 5e-324
        assert record["probability"] == 0.5
        assert record["occurrences"] == 2
        verify_selection_record(record, options)


def test_snapshot_and_restore_reproduce_choices_on_resume():
    options = validate_prompt_format_options(_OPTIONS)
    rng = random.Random(5)
    for _ in range(17):
        render_prompt_format_options(_MARKED, options, rng)
    snapshot = serialize_rng_state(rng)
    expected = [render_prompt_format_options(_MARKED, options, rng) for _ in range(25)]

    resumed = random.Random(0)
    restore_rng_state(resumed, snapshot)
    assert [render_prompt_format_options(_MARKED, options, resumed) for _ in range(25)] == expected


def test_sampler_records_alternative_per_call_and_replays_from_seed():
    def run(seed: int) -> list[tuple[str, dict]]:
        sampler = PromptSampler([_MARKED], random.Random(seed), prompt_format_options=_OPTIONS)
        out = []
        for _ in range(10):
            prompt = sampler.build(_parent(), [], _problem(), extra_context="")
            out.append((prompt, sampler.last_metadata["stochastic_formatting"]))
        return out

    first, second = run(11), run(11)
    assert first == second
    for _, meta in first:
        assert {sel["name"] for sel in meta["selections"]} == {"tone", "style"}


# -- byte-identity without declared alternatives ------------------------------


def test_marker_free_template_is_byte_identical_and_draws_nothing():
    plain_sampler = PromptSampler([], random.Random(3))
    declared_sampler = PromptSampler([], random.Random(3), prompt_format_options=_OPTIONS)
    plain = plain_sampler.build(_parent(), [], _problem(), extra_context="", template=_PLAIN)
    declared = declared_sampler.build(
        _parent(), [], _problem(), extra_context="", template=_PLAIN
    )
    assert plain == declared
    assert plain_sampler.rng.getstate() == declared_sampler.rng.getstate()
    assert "stochastic_formatting" not in declared_sampler.last_metadata

    rng = random.Random(8)
    state = rng.getstate()
    assert render_prompt_format_options(_PLAIN, _OPTIONS, rng) == (
        _PLAIN,
        {"enabled": False, "selections": []},
    )
    assert rng.getstate() == state


# -- externalized file alternatives -------------------------------------------


def _write(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_file_alternatives_resolve_with_hash_provenance(tmp_path):
    digest = _write(tmp_path / "prompts" / "terse.txt", b"Answer tersely.\n")
    resolved = resolve_prompt_alternative_sources(
        {"tone": [{"path": "prompts/terse.txt", "sha256": digest, "weight": 2}, "Inline."]},
        tmp_path,
    )
    assert resolved["tone"][0] == {
        "text": "Answer tersely.\n",
        "source_path": "prompts/terse.txt",
        "source_sha256": digest,
        "weight": 2,
    }
    options = validate_prompt_format_options(resolved)
    _, meta = render_prompt_format_options("[[prompt:tone]]", options, random.Random(0))
    selection = meta["selections"][0]
    if selection["choice_index"] == 0:
        assert selection["source_sha256"] == digest
        assert selection["source_path"] == "prompts/terse.txt"
    verify_selection_record(selection, options)


def test_file_alternative_hash_mismatch_fails_closed(tmp_path):
    _write(tmp_path / "a.txt", b"real\n")
    with pytest.raises(PromptVariantError, match="sha256 mismatch"):
        load_prompt_alternative_file(tmp_path, "a.txt", expected_sha256="0" * 64)


@pytest.mark.parametrize(
    "path", ["../outside.txt", "/etc/passwd", "a/../b.txt", "a\\b.txt", "C:/x.txt", ""]
)
def test_file_alternative_paths_must_stay_inside_problem_dir(tmp_path, path):
    with pytest.raises(PromptVariantError):
        load_prompt_alternative_file(tmp_path, path)


def test_file_alternative_rejects_invalid_utf8_and_unknown_fields(tmp_path):
    _write(tmp_path / "bad.txt", b"\xff\xfe")
    with pytest.raises(PromptVariantError, match="UTF-8"):
        load_prompt_alternative_file(tmp_path, "bad.txt")
    _write(tmp_path / "ok.txt", b"ok")
    with pytest.raises(PromptVariantError, match="unsupported fields"):
        resolve_prompt_alternative_sources(
            {"tone": [{"path": "ok.txt", "text": "smuggled"}]}, tmp_path
        )


def test_tampered_resolved_alternative_is_rejected():
    digest = hashlib.sha256(b"original").hexdigest()
    with pytest.raises(PromptTemplateError, match="does not match source_sha256"):
        validate_prompt_format_options(
            {"tone": [{"text": "tampered", "source_path": "a.txt", "source_sha256": digest}]}
        )
    with pytest.raises(PromptTemplateError, match="together"):
        validate_prompt_format_options({"tone": [{"text": "x", "source_path": "a.txt"}]})


def test_tampered_selection_record_is_rejected():
    options = validate_prompt_format_options(_OPTIONS)
    record = replay_prompt_alternative_selections(
        "[[prompt:tone]]", options, random.Random(2), draws=1
    )[0][0]
    for key, value in [
        ("text_sha256", "f" * 64),
        ("probability", 0.5),
        ("choice_index", 2),
        ("choice_index", 9),
        ("name", "unknown"),
    ]:
        with pytest.raises(PromptVariantError):
            verify_selection_record({**record, key: value}, options)


def test_cli_config_resolves_file_alternatives_relative_to_problem_dir(tmp_path):
    from libreevolve.cli import _build_config

    digest = _write(tmp_path / "prompts" / "hint.txt", b"Use a heap.")
    (tmp_path / "config.yaml").write_text(
        "prompt_format_options:\n"
        "  hint:\n"
        f"    - {{path: prompts/hint.txt, sha256: {digest}, weight: 1}}\n"
        "    - {text: Use a list., weight: 0}\n",
        encoding="utf-8",
    )
    problem = SimpleNamespace(problem_dir=tmp_path, name="variants")
    config = _build_config(problem)
    assert config.prompt_format_options["hint"][0]["source_sha256"] == digest
    assert config.prompt_format_options["hint"][1]["weight"] == 0.0

    (tmp_path / "prompts" / "hint.txt").write_bytes(b"Tampered.")
    with pytest.raises(ConfigError, match="sha256 mismatch"):
        _build_config(SimpleNamespace(problem_dir=tmp_path, name="variants"))
