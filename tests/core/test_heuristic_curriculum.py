from copy import deepcopy

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.curriculum import CurriculumPhaseSpec, prepare_curriculum


def test_prepare_exploration_then_refinement_without_side_effects(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base = Config(explore_ratio=0.4, mutation_mode="full")
    before = deepcopy(base)
    phases = [
        CurriculumPhaseSpec("explore", {"explore_ratio": 0.7, "mutation_mode": "full"}),
        CurriculumPhaseSpec("refine", {"explore_ratio": 0.1, "mutation_mode": "diff"}, "top_k_archive"),
    ]
    prepared = prepare_curriculum(base, phases)
    assert [p.directory for p in prepared] == ["explore", "refine"]
    assert [p.config.explore_ratio for p in prepared] == [0.7, 0.1]
    assert [p.config.mutation_mode for p in prepared] == ["full", "diff"]
    assert [p.handoff_mode for p in prepared] == ["best_program", "top_k_archive"]
    assert base == before
    assert list(tmp_path.iterdir()) == []


def test_mutable_options_are_isolated():
    base = Config(validator_env_allowlist=["BASE"])
    overrides = {"validator_env_allowlist": ["EXTRA"]}
    prepared = prepare_curriculum(base, [CurriculumPhaseSpec("one", overrides), CurriculumPhaseSpec("two", overrides), CurriculumPhaseSpec("three", handoff_mode="best_construction")])
    prepared[0].config.validator_env_allowlist.append("CHANGED")
    assert prepared[1].config.validator_env_allowlist == ["EXTRA"]
    assert prepared[2].config.validator_env_allowlist == ["BASE"]
    assert base.validator_env_allowlist == ["BASE"]
    assert overrides == {"validator_env_allowlist": ["EXTRA"]}


@pytest.mark.parametrize("override", [{"explore_ratio": 2}, {"mutation_mode": "wrong"}, {"unknown_option": 1}])
def test_invalid_later_phase_rejected_without_mutating_inputs(override):
    base = Config()
    before = deepcopy(base)
    phases = [CurriculumPhaseSpec("one", {"explore_ratio": 0.7}), CurriculumPhaseSpec("two", override)]
    with pytest.raises((ValueError, ConfigError)):
        prepare_curriculum(base, phases)
    assert base == before
    assert phases[0].config_overrides == {"explore_ratio": 0.7}


@pytest.mark.parametrize("name", ["", ".", "..", "../outside", "/absolute", "a/b", "a\\b", "C:drive", "bad.", "bad ", " train", "train\u00a0", "NUL.txt", "bad\x00name", "bad?name"])
def test_reject_unsafe_directory_names(name):
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec(name)])


@pytest.mark.parametrize("names", [("same", "same"), ("Phase", "phase"), ("é", "e\u0301"), ("ß\u0301", "sś")])
def test_reject_portable_directory_collisions(names):
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec(name) for name in names])


def test_reject_invalid_handoff_and_empty_curriculum():
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec("bad", handoff_mode="unknown")])
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [])
