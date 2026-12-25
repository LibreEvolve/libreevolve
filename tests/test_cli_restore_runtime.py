"""Offline CLI tests for ``resume --restore-runtime-from-manifest`` (#305).

Each source run is a real ``run --controller-checkpoint`` interrupted by the
scripted fake LLM mid-generation (exit 130). No provider is called and the
network is blocked.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.cli import EXIT_RESUME_REFUSED, RUNTIME_RESTORE_REFUSAL_PREFIX
from libreevolve.core.controller_checkpoint import controller_checkpoint_path
from tests.test_cli import (  # noqa: F401 - fixtures are found by name
    _Scripted,
    _interrupted_run,
    _invoke,
    _no_network,
    _tree,
    fake_llm,
)


def _history_trace(run_dir: Path) -> list[tuple]:
    rows = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [(row["id"], row["parent_id"], row["generation"]) for row in rows]


def _runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


def _resume(source: Path, task: Path, name: str, *extra: str):
    return _invoke(
        "resume", str(source), "--problem", str(task), "--run-name", name,
        "--restore-runtime-from-manifest", *extra,
    )


def test_restore_flag_round_trip_continues_the_interrupted_run(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    before = _tree(source)

    result = _resume(source, task, "restored")
    assert result.exit_code == 0, result.output + result.stderr
    assert "Runtime restore validated: archive replay verified" in result.output
    assert _tree(source) == before

    restored = tmp_path / "runs" / "restored"
    runtime = _runtime(restored)
    assert runtime["status"] == "completed"
    record = runtime["runtime_restore"]
    assert record["schema"] == "libreevolve.runtime_restore_applied.v1"
    assert record["source_run_dir_name"] == "source"
    assert record["archive_replay_status"] == "verified"

    fake_llm["llm"] = _Scripted()
    plain = _invoke("resume", str(source), "--problem", str(task), "--run-name", "plain")
    assert plain.exit_code == 0, plain.output
    assert _history_trace(restored) == _history_trace(tmp_path / "runs" / "plain")
    assert "runtime_restore" not in _runtime(tmp_path / "runs" / "plain")


def _add_problem_file(task: Path, source: Path) -> None:
    (task / "notes.md").write_bytes(b"A new fictional problem file.\n")


def _tamper_checkpoint(task: Path, source: Path) -> None:
    path = controller_checkpoint_path(source)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"]["budget"]["counters"]["evaluations"] += 3
    path.write_bytes(json.dumps(record).encode("utf-8"))


def _drop_archive_evidence(task: Path, source: Path) -> None:
    path = source / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["runtime"].pop("history")
    path.write_bytes(json.dumps(manifest).encode("utf-8"))


def _edit_history(task: Path, source: Path) -> None:
    path = source / "history.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    # The seed row is admitted to the archive, so the replay sees the edit.
    record = json.loads(lines[0])
    assert record["generation"] == 0
    record["fitness"] = 0.123
    record["metrics"] = {"score": 0.123}
    lines[0] = json.dumps(record)
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def _drop_archive_event(task: Path, source: Path) -> None:
    path = source / "archive_events.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_bytes(("\n".join(lines[:-1]) + "\n").encode("utf-8"))


def _drop_manifest(task: Path, source: Path) -> None:
    (source / "manifest.json").unlink()


def _no_change(task: Path, source: Path) -> None:
    return None


@pytest.mark.parametrize(
    ("change", "flags", "code", "kind"),
    [
        (_add_problem_file, (), "problem_hash_mismatch", "incompatible"),
        (_no_change, ("--seed", "8"), "seed_mismatch", "incompatible"),
        (_no_change, ("--max-evaluations", "50"), "budget_limits_mismatch", "incompatible"),
        (
            _no_change,
            ("--backends", "ollama:fictional-model", "--backends", "ollama:fictional-model"),
            "backend_count_mismatch",
            "incompatible",
        ),
        (_tamper_checkpoint, (), "checkpoint_payload_digest_mismatch", "tampered"),
        (_drop_archive_evidence, (), "archive_unverified", "tampered"),
        (_drop_archive_event, (), None, "tampered"),
        (_drop_manifest, (), "manifest_missing", "tampered"),
    ],
)
def test_restore_flag_refusals_exit_4_with_a_diagnostic_and_write_nothing(
    tmp_path, fake_llm, change, flags, code, kind
):
    task, source = _interrupted_run(tmp_path, fake_llm)
    change(task, source)
    before = _tree(source)

    result = _resume(source, task, "refused", *flags)
    assert result.exit_code == EXIT_RESUME_REFUSED, result.output + result.stderr
    diagnostic = json.loads(result.stderr.splitlines()[0])
    assert diagnostic["kind"] == "resume_refused"
    assert diagnostic["code"].startswith(RUNTIME_RESTORE_REFUSAL_PREFIX)
    if code is None:
        assert diagnostic["code"].startswith(RUNTIME_RESTORE_REFUSAL_PREFIX + "archive_")
    else:
        assert diagnostic["code"] == RUNTIME_RESTORE_REFUSAL_PREFIX + code
    assert diagnostic["restore_kind"] == kind
    assert diagnostic["remedy"]
    assert f"resume refused [{diagnostic['code']}]" in result.stderr
    assert not (tmp_path / "runs" / "refused").exists()
    assert _tree(source) == before


def test_history_edit_outside_the_replay_is_still_refused_by_the_bundle(tmp_path, fake_llm):
    # The archive replay compares admissions and the committed event stream;
    # a score edit that changes neither passes it, and the resume bundle's
    # own history check then refuses the run before anything is written.
    task, source = _interrupted_run(tmp_path, fake_llm)
    _edit_history(task, source)
    result = _resume(source, task, "refused")
    assert result.exit_code == EXIT_RESUME_REFUSED, result.output + result.stderr
    assert json.loads(result.stderr.splitlines()[0])["code"] == "history_mismatch"
    assert not (tmp_path / "runs" / "refused").exists()


def test_resume_without_the_flag_keeps_its_diagnostic_shape(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    result = _invoke(
        "resume", str(source), "--problem", str(task), "--run-name", "source",
    )
    assert result.exit_code == EXIT_RESUME_REFUSED
    diagnostic = json.loads(result.stderr.splitlines()[0])
    assert set(diagnostic) == {"kind", "code", "message"}
    assert diagnostic["code"] == "resume_same_run_dir"


def test_restore_flag_is_documented_on_resume_only():
    from click.testing import CliRunner

    from libreevolve.cli import cli

    resume_help = CliRunner().invoke(cli, ["resume", "--help"]).output
    run_help = CliRunner().invoke(cli, ["run", "--help"]).output
    assert "--restore-runtime-from-manifest" in resume_help
    assert "--restore-runtime-from-manifest" not in run_help
