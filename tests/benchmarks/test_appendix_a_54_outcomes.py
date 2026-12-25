"""Lint and regression tests for the AlphaEvolve Appendix A 54-target audit.

The committed audit must be well formed, list all 54 shapes exactly once, and
every certified entry must name a committed witness that matches its pinned
hash and passes exact verification. Negative fixtures tamper with copies of
the audit and require explicit rejection. Everything is offline.
"""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import shutil

import pytest

from libreevolve.problems.benchmarks import appendix_a_audit as audit
from libreevolve.problems.benchmarks import appendix_a_constructions as constructions
from libreevolve.problems.benchmarks.tensor_rank_witness import verify_witness_record


@pytest.fixture(scope="module")
def committed() -> dict:
    return audit.load_audit()


@pytest.fixture()
def workdir(tmp_path: Path) -> Path:
    """A private copy of the audit directory that tests may corrupt."""

    target = tmp_path / "appendix_a"
    shutil.copytree(audit.AUDIT_DIR, target)
    return target


def _target(data: dict, shape: tuple[int, int, int]) -> dict:
    return next(t for t in data["targets"] if tuple(t["shape"]) == shape)


def _issues(data: object, root: Path = audit.AUDIT_DIR) -> str:
    report = audit.check_audit(data, root)
    assert not report.valid
    return "\n".join(report.issues)


# --- the committed audit ----------------------------------------------------


def test_committed_audit_passes_lint() -> None:
    report = audit.check_audit()
    assert report.valid, report.issues
    assert dict(report.comparison_counts) == {"matches": 38, "improves": 14, "behind": 2}
    assert dict(report.status_counts) == {"certified": 16, "claimed_only": 2, "not_attempted": 36}


def test_all_54_shapes_appear_exactly_once(committed: dict) -> None:
    shapes = [tuple(t["shape"]) for t in committed["targets"]]
    assert len(audit.EXPECTED_SHAPES) == len(set(audit.EXPECTED_SHAPES)) == 54
    assert len(shapes) == len(set(shapes)) == 54
    assert set(shapes) == set(audit.EXPECTED_SHAPES)


def test_every_certified_entry_has_an_exactly_verified_witness(committed: dict) -> None:
    certified = [t for t in committed["targets"] if t["libreevolve"]["status"] == "certified"]
    assert certified
    for target in certified:
        ref = target["libreevolve"]["witness"]
        path = audit.AUDIT_DIR / ref["path"]
        assert path.is_file(), ref["path"]
        assert audit.pin(path.read_bytes()) == ref["sha256"]
        result = verify_witness_record(json.loads(path.read_text(encoding="utf-8")))
        assert result.valid, (ref["path"], result.issues)
        assert result.shape == tuple(target["shape"])
        assert result.claimed_rank <= target["alphaevolve"]["rank"]
        assert ref["path"] in committed["witnesses"]


def test_uncertified_entries_say_so_plainly(committed: dict) -> None:
    for target in committed["targets"]:
        life = target["libreevolve"]
        if life["status"] == "certified":
            continue
        assert life["witness"] is None
        assert "not reproduced" in life["note"] or "No witness" in life["note"]


def test_no_alphaevolve_improvement_is_claimed_as_reproduced(committed: dict) -> None:
    # Overclaim tripwire: the repository holds only classical constructions,
    # none of which reaches any of the 14 improved ranks. Change this only
    # together with a committed witness that passes the lint.
    improved = [t for t in committed["targets"] if t["alphaevolve"]["comparison"] == "improves"]
    assert len(improved) == 14
    assert all(t["libreevolve"]["status"] != "certified" for t in improved)


def test_transcription_spot_checks(committed: dict) -> None:
    # Independent second transcription of rows from arXiv:2506.13131v1
    # Table 3: (best known, AlphaEvolve).
    expected = {
        (2, 2, 2): (7, 7),
        (2, 4, 5): (33, 32),
        (2, 4, 7): (46, 45),
        (2, 4, 8): (52, 51),
        (2, 5, 6): (48, 47),
        (3, 3, 3): (23, 23),
        (3, 4, 6): (56, 54),
        (3, 4, 7): (66, 63),
        (3, 4, 8): (75, 74),
        (3, 5, 6): (70, 68),
        (3, 5, 7): (82, 80),
        (4, 4, 4): (49, 48),
        (4, 4, 5): (62, 61),
        (4, 4, 7): (87, 85),
        (4, 4, 8): (98, 96),
        (4, 4, 9): (104, 108),
        (4, 5, 6): (93, 90),
        (5, 5, 5): (93, 93),
        (6, 6, 6): (153, 156),
    }
    for shape, (best, alpha) in expected.items():
        target = _target(committed, shape)
        assert (target["best_known"]["rank"], target["alphaevolve"]["rank"]) == (best, alpha), shape
    assert _target(committed, (4, 4, 7))["best_known"]["references"] == ["smirnov2013", "strassen1969"]
    assert committed["references"]["strassen1969"]["paper_ref"] == 95


def test_fields_follow_the_caption(committed: dict) -> None:
    complex_shapes = {tuple(t["shape"]) for t in committed["targets"] if t["field"] == "C"}
    assert complex_shapes == {(3, 4, 7), (4, 4, 4), (4, 4, 8)}
    assert all(t["characteristic"] == 0 for t in committed["targets"])


def test_committed_witnesses_regenerate_byte_for_byte() -> None:
    lines: list[str] = []
    assert constructions.main([], out=lines.append) == 0, lines
    for name, (witness, _) in constructions.classical_witnesses().items():
        assert verify_witness_record(witness.to_record(field="Z")).valid, name


def test_cli_reports_counts() -> None:
    lines: list[str] = []
    assert audit.main(["--table"], out=lines.append) == 0
    assert sum(line.startswith("<") for line in lines) == 54
    assert any("libreevolve=claimed_only" in line for line in lines if line.startswith("<4,4,4>"))


# --- negative fixtures --------------------------------------------------------


def test_duplicate_and_missing_shapes_are_rejected(committed: dict) -> None:
    data = copy.deepcopy(committed)
    data["targets"][1] = copy.deepcopy(data["targets"][0])
    text = _issues(data)
    assert "duplicate" in text
    assert "missing target (2, 2, 3)" in text


def test_dropped_target_is_rejected(committed: dict) -> None:
    data = copy.deepcopy(committed)
    data["targets"] = [t for t in data["targets"] if tuple(t["shape"]) != (6, 6, 6)]
    text = _issues(data)
    assert "expected 54 targets, found 53" in text
    assert "missing target (6, 6, 6)" in text


def test_status_cannot_be_inferred_without_a_witness(committed: dict) -> None:
    data = copy.deepcopy(committed)
    target = _target(data, (4, 4, 4))
    target["libreevolve"].update(status="certified", weaker_witnesses=[])
    assert "certified without a witness" in _issues(data)


def test_higher_rank_witness_cannot_certify(committed: dict) -> None:
    data = copy.deepcopy(committed)
    life = _target(data, (4, 4, 4))["libreevolve"]
    life.update(status="certified", witness=life["weaker_witnesses"][0], weaker_witnesses=[])
    assert "exceeds AlphaEvolve rank 48" in _issues(data)


def test_witness_for_another_shape_cannot_certify(committed: dict) -> None:
    data = copy.deepcopy(committed)
    donor = _target(data, (2, 2, 2))["libreevolve"]["witness"]
    life = _target(data, (2, 3, 3))["libreevolve"]
    life.update(status="certified", witness=copy.deepcopy(donor))
    assert "differs from target (2, 3, 3)" in _issues(data)


def test_hash_tamper_is_rejected(committed: dict, workdir: Path) -> None:
    path = workdir / "witnesses" / "n3_m3_p3_rank23.json"
    path.write_bytes(path.read_bytes().replace(b'"rank": 23,', b'"rank": 23, ', 1))
    assert "does not match its pinned sha256" in _issues(committed, workdir)


def test_repinned_corrupt_witness_fails_exact_verification(committed: dict, workdir: Path) -> None:
    path = workdir / "witnesses" / "n2_m2_p2_rank7.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["w"][0][0] = 2
    path.write_text(json.dumps(record), encoding="utf-8")
    data = copy.deepcopy(committed)
    _target(data, (2, 2, 2))["libreevolve"]["witness"]["sha256"] = audit.pin(path.read_bytes())
    assert "exact verification failed" in _issues(data, workdir)


def test_missing_witness_file_is_rejected(committed: dict, workdir: Path) -> None:
    (workdir / "witnesses" / "n2_m2_p5_rank18.json").unlink()
    assert "does not exist" in _issues(committed, workdir)


def test_orphan_witness_file_is_rejected(committed: dict, workdir: Path) -> None:
    shutil.copy(workdir / "witnesses" / "n2_m2_p2_rank7.json", workdir / "witnesses" / "extra.json")
    assert "witnesses/extra.json is not referenced" in _issues(committed, workdir)


@pytest.mark.parametrize("bad_path", ["../appendix_a_audit.py", "/etc/passwd", "witnesses\\x.json", ""])
def test_witness_path_must_stay_inside_audit_dir(committed: dict, bad_path: str) -> None:
    data = copy.deepcopy(committed)
    _target(data, (2, 2, 2))["libreevolve"]["witness"]["path"] = bad_path
    assert not audit.check_audit(data).valid


def test_f2_witness_cannot_certify_characteristic_zero(committed: dict, workdir: Path) -> None:
    path = workdir / "witnesses" / "n2_m2_p2_rank7.json"
    path.write_bytes(path.read_bytes().replace(b'"field": "Z"', b'"field": "F2"'))
    data = copy.deepcopy(committed)
    ref = _target(data, (2, 2, 2))["libreevolve"]["witness"]
    ref.update(field="F2", sha256=audit.pin(path.read_bytes()))
    assert "does not certify a result over R" in _issues(data, workdir)


def test_undercounted_certification_is_rejected(committed: dict) -> None:
    data = copy.deepcopy(committed)
    life = _target(data, (2, 2, 2))["libreevolve"]
    life.update(status="claimed_only", weaker_witnesses=[life["witness"]], witness=None)
    assert "should be certified" in _issues(data)


def test_wrong_comparison_and_field_are_rejected(committed: dict) -> None:
    data = copy.deepcopy(committed)
    _target(data, (4, 4, 9))["alphaevolve"]["comparison"] = "matches"
    _target(data, (4, 4, 4))["field"] = "R"
    text = _issues(data)
    assert "should be 'behind'" in text
    assert "complex-valued shapes" in text


def test_rank_edit_breaks_caption_counts(committed: dict) -> None:
    data = copy.deepcopy(committed)
    alpha = _target(data, (6, 6, 6))["alphaevolve"]
    alpha.update(rank=153, comparison="matches")
    assert "differ from the caption" in _issues(data)


def test_unknown_reference_and_status_are_rejected(committed: dict) -> None:
    data = copy.deepcopy(committed)
    _target(data, (2, 3, 3))["best_known"]["references"] = ["nobody2099"]
    _target(data, (2, 3, 4))["libreevolve"]["status"] = "reproduced"
    text = _issues(data)
    assert "unknown reference 'nobody2099'" in text
    assert "status must be one of" in text


@pytest.mark.parametrize("garbage", [None, [], "audit", {"schema": audit.AUDIT_SCHEMA}, {"targets": 3}])
def test_garbage_fails_closed_without_raising(garbage: object, tmp_path: Path) -> None:
    if garbage is None:
        report = audit.check_audit(None, tmp_path)  # no file present
    else:
        report = audit.check_audit(garbage)
    assert not report.valid
    assert report.issues


def test_modules_import_no_search_or_model_code() -> None:
    for module in (audit, constructions):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported = {
            name.name if isinstance(node, ast.Import) else node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for name in (node.names if isinstance(node, ast.Import) else [node])
        }
        for name in imported:
            assert not name.startswith(("libreevolve.llm", "libreevolve.core")), name
            assert name.split(".")[0] not in {"requests", "urllib", "http", "socket", "subprocess"}, name
