"""A partial backup must never replay work that has already consumed the budget."""
from __future__ import annotations

import json
import shutil
from unittest.mock import patch

import pytest

from libreevolve.core import evolve_resume, loop
from libreevolve.core.controller_checkpoint import controller_checkpoint_path
from libreevolve.core.evolve_resume import (
    EvolveResumeError,
    dispatch_intent_path,
    load_dispatch_intent_charges,
    load_evolve_resume_bundle,
)
from tests.core.test_evolve_resume import (
    RESPONSES,
    _config,
    _interrupted,
    _Interrupt,
    _problem,
    _ScriptedLLM,
)


def _refused(run_dir):
    before = {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}
    with pytest.raises(EvolveResumeError) as error:
        load_evolve_resume_bundle(run_dir)
    assert error.value.code == "checkpoint_source_mismatch"
    assert before == {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}


def test_same_run_mixed_backup_is_rejected_with_or_without_manifest(tmp_path, monkeypatch):
    save = evolve_resume.write_controller_checkpoint
    snapshots = {}

    def capture(path, checkpoint):
        result = save(path, checkpoint)
        snapshots[checkpoint.cursor.next_step] = result.read_bytes()
        return result

    monkeypatch.setattr(evolve_resume, "write_controller_checkpoint", capture)
    _, run = _interrupted(tmp_path, "late", proposals_per_generation=2, interrupt_at=6)
    assert load_evolve_resume_bundle(run).start_step == 6
    controller_checkpoint_path(run).write_bytes(snapshots[2])
    _refused(run)
    (run / "manifest.json").unlink()
    _refused(run)


@pytest.fixture(scope="module")
def interrupted_source(tmp_path_factory):
    _, run = _interrupted(
        tmp_path_factory.mktemp("interrupted"), "source", proposals_per_generation=3,
        interrupt_at=4,
    )
    return run


@pytest.fixture
def partial(tmp_path, interrupted_source):
    return shutil.copytree(interrupted_source, tmp_path / "copy")


def test_abrupt_exit_without_terminal_manifest_keeps_complete_reservations(partial):
    (partial / "manifest.json").unlink()
    with dispatch_intent_path(partial).open("ab") as stream:
        stream.write(b'{"schema":')
    bundle = load_evolve_resume_bundle(partial)
    assert bundle.start_step == 3
    assert bundle.validation["history_programs_after_checkpoint"] == 1
    assert bundle.uncertain_charges == {
        "llm_calls": 2, "llm_provider_attempts": 2, "evaluations": 1,
    }


def test_failed_request_after_checkpoint_still_needs_its_intent(tmp_path):
    class Failing(_ScriptedLLM):
        def generate(self, prompt, role="mutation"):
            if len(self.prompts) == 3:
                self.prompts.append(prompt)
                raise RuntimeError("provider unavailable")
            return super().generate(prompt, role)

    config = _config(tmp_path, "failed", max_generations=3, proposals_per_generation=3)
    with (
        patch.object(loop, "build_llm", return_value=Failing(RESPONSES, interrupt_at=4)),
        pytest.raises(_Interrupt),
    ):
        loop.evolve(_problem(tmp_path), config, controller_checkpoint=True)
    run = tmp_path / "runs" / "failed"
    bundle = load_evolve_resume_bundle(run)
    assert bundle.start_step == 3
    assert bundle.validation["history_programs_after_checkpoint"] == 0
    path = dispatch_intent_path(run)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["step"] == 3
    rows[0]["step"] = 5
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _refused(run)


def test_crash_after_failed_evaluation_before_program_log(partial):
    (partial / "manifest.json").unlink()
    history = partial / "history.jsonl"
    lines = history.read_bytes().splitlines(keepends=True)
    failed = json.loads((partial / "failure_history.jsonl").read_bytes().splitlines()[-1])
    assert failed["program_id"] == json.loads(lines[-1])["id"]
    history.write_bytes(b"".join(lines[:-1]))
    # The evaluation event and failure record were saved before the program.
    assert load_evolve_resume_bundle(partial).uncertain_charges["evaluations"] == 1
    path = dispatch_intent_path(partial)
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    _refused(partial)


def test_uncovered_adapter_retries_are_reported_separately(partial):
    path = partial / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["runtime"]["consumed"]["llm_provider_attempts"] += 3
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EvolveResumeError) as error:
        load_evolve_resume_bundle(partial)
    assert error.value.code == "insufficient_provider_reservation"


@pytest.mark.parametrize("damage", ["wrong_step", "missing_evaluation", "missing_log"])
def test_completed_work_needs_its_own_reservations(partial, damage):
    path = dispatch_intent_path(partial)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if damage == "missing_log":
        path.unlink()
    else:
        (partial / "manifest.json").unlink()
        if damage == "wrong_step":
            # The same aggregate call budget cannot cover a different proposal.
            assert rows[0]["step"] == 3
            rows[0]["step"] = 5
        else:
            # Isolate the missing reservation from sequence corruption.
            first_sequence = rows[0]["sequence"]
            rows = [row for row in rows if row["kind"] != "evaluation"]
            for sequence, row in enumerate(rows, start=first_sequence):
                row["sequence"] = sequence
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        if damage == "missing_evaluation":
            assert load_dispatch_intent_charges(path) == {
                "llm_calls": 2, "llm_provider_attempts": 2, "evaluations": 0,
            }
    _refused(partial)


@pytest.mark.parametrize("field", ["last_next_step", "last_generations_completed", "run_fingerprint"])
def test_conflicting_manifest_checkpoint_is_rejected(partial, field):
    path = partial / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    published = manifest["runtime"]["evolve_controller_checkpoint"]
    published[field] = "0" * 64 if field == "run_fingerprint" else published[field] + 1
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _refused(partial)
