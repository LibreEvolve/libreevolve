"""Focused tests for restoring a manifest-only runtime RNG snapshot."""

from __future__ import annotations

import json
import random

import pytest

from libreevolve.core.controller_checkpoint import restore_rng_state
from libreevolve.core.loop import _runtime_rng_state
from libreevolve.core.runtime_restore import (
    RuntimeRestoreTamperError,
    _manifest_rng_record,
)


def _rng_from_record(record: dict) -> random.Random:
    rng = random.Random(0)
    converted = _manifest_rng_record({"runtime": {"rng": record}})
    assert converted is not None
    restore_rng_state(rng, converted)
    return rng


def test_manifest_rng_writer_round_trips_advanced_cached_gaussian():
    source = random.Random(9182)
    source.random()
    source.gauss(0.0, 1.0)  # Populate random.Random's cached Gaussian value.
    record = _runtime_rng_state(source, 9182)
    expected = [source.random(), source.gauss(0.0, 1.0), source.getrandbits(32)]

    restored = _rng_from_record(record)

    assert [restored.random(), restored.gauss(0.0, 1.0), restored.getrandbits(32)] == expected


@pytest.mark.parametrize("runtime", [{}, {"other": "legacy"}])
def test_absent_legacy_rng_evidence_is_omitted(runtime):
    assert _manifest_rng_record({"runtime": runtime}) is None


@pytest.mark.parametrize(
    "edit",
    [
        lambda row: row.update(status={"internal_state": [12345]}),
        lambda row: row.pop("status"),
        lambda row: row.update(status="invalid"),
        lambda row: row.update(status="snapshotted"),
        lambda row: row.update(state=[]),
        lambda row: row["state"].update(internal_state=[1, 2, 3]),
    ],
)
def test_present_malformed_rng_record_has_serializable_state_free_diagnostic(edit):
    record = _runtime_rng_state(random.Random(9182), 9182)
    edit(record)

    with pytest.raises(RuntimeRestoreTamperError) as caught:
        _manifest_rng_record({"runtime": {"rng": record}})

    diagnostic = caught.value.diagnostic()
    assert diagnostic["kind"] == "tampered"
    assert diagnostic["code"].startswith("rng_")
    assert "internal_state" not in json.dumps(diagnostic)
    json.dumps(diagnostic, allow_nan=False)


@pytest.mark.parametrize("record", [None, [], "broken"])
def test_present_nonmapping_rng_record_is_tampering(record):
    with pytest.raises(RuntimeRestoreTamperError):
        _manifest_rng_record({"runtime": {"rng": record}})


def test_seed_omission_and_mismatch():
    record = _runtime_rng_state(random.Random(9182), 9182)
    manifest = {"runtime": {"rng": record}}
    assert _manifest_rng_record(manifest, expected_seed=9182) is not None
    for bad_seed in (9183, None, True, "9182"):
        record["seed"] = bad_seed
        with pytest.raises(RuntimeRestoreTamperError):
            _manifest_rng_record(manifest, expected_seed=9182)
    del record["seed"]
    assert _manifest_rng_record(manifest, expected_seed=9182) is not None


def test_empty_record_is_malformed():
    with pytest.raises(RuntimeRestoreTamperError):
        _manifest_rng_record({"runtime": {"rng": {}}})


def test_malformed_state_with_matching_digest_is_rejected():
    from libreevolve.core.loop import _hash_rng_state_payload

    record = _runtime_rng_state(random.Random(9182), 9182)
    record["state"]["internal_state"] = [12345]
    record["state_sha256"] = _hash_rng_state_payload(record["state"])
    with pytest.raises(RuntimeRestoreTamperError) as caught:
        _manifest_rng_record({"runtime": {"rng": record}})
    diagnostic = json.dumps(caught.value.diagnostic(), allow_nan=False)
    assert "12345" not in diagnostic


def test_plan_fallback_note_seed_check_and_checkpoint_precedence(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from libreevolve.core import runtime_restore as rr
    from libreevolve.core.config import Config
    from libreevolve.core.controller_checkpoint import serialize_rng_state

    config = Config(seed=9182)
    manifest = {"runtime": {}}
    checkpoint = None
    monkeypatch.setattr(rr, "read_run_manifest", lambda path: manifest)
    monkeypatch.setattr(rr, "validate_restore_compatibility", lambda *a, **k: None)
    monkeypatch.setattr(rr, "_load_checkpoint", lambda *a: checkpoint)
    monkeypatch.setattr(rr, "_replay_archive", lambda *a: {})
    monkeypatch.setattr(rr, "_snapshot_from_manifest", lambda *a: None)
    monkeypatch.setattr(rr, "pre_apply_budget", lambda *a, **k: SimpleNamespace(exhausted_limits=()))

    def plan():
        return rr.plan_runtime_restore(tmp_path, config, objective_schema={}, problem_dir=tmp_path)

    absent = plan()
    assert absent.rng_source is None
    assert "no saved RNG state; the run RNG restarts from config.seed" in absent.notes
    assert absent.restore_rng(config).random() == random.Random(config.seed).random()

    source = random.Random(config.seed)
    source.gauss(0, 1)
    manifest["runtime"]["rng"] = _runtime_rng_state(source, config.seed)
    saved = plan()
    assert saved.rng_source == rr.RNG_SOURCE_MANIFEST
    assert saved.restore_rng(config).gauss(0, 1) == source.gauss(0, 1)
    manifest["runtime"]["rng"]["seed"] += 1
    with pytest.raises(RuntimeRestoreTamperError):
        plan()

    checkpoint_rng = random.Random(123)
    checkpoint = SimpleNamespace(rng_state=serialize_rng_state(checkpoint_rng))
    manifest["runtime"]["rng"] = {"status": "damaged"}
    restored = plan()
    assert restored.rng_source == rr.RNG_SOURCE_CHECKPOINT
    assert restored.restore_rng(config).random() == checkpoint_rng.random()
