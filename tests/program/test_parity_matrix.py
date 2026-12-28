"""Offline checks for the AlphaEvolve source-claim parity matrix (#408)."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools import parity_matrix as pm

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def matrix_data() -> dict:
    return json.loads((ROOT / pm.MATRIX_PATH).read_text(encoding="utf-8"))


@pytest.fixture()
def repo(tmp_path: Path, matrix_data: dict) -> Path:
    """A minimal copy of the files the committed matrix references."""

    paths = {pm.MATRIX_PATH, pm.MARKDOWN_PATH, matrix_data["source"]["record"]}
    for ref in matrix_data["verifier_records"]:
        paths.add(ref["path"])
    for claim in matrix_data["claims"]:
        paths.update(claim["code"])
        paths.update(test.partition("::")[0] for test in claim["tests"])
    for rel in paths:
        source = ROOT / rel
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            target.mkdir(exist_ok=True)
        else:
            shutil.copyfile(source, target)
    return tmp_path


def _as_crlf(data: bytes) -> bytes:
    """Simulate a CRLF checkout whether the working tree is LF or already CRLF."""

    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def _claim(data: dict, claim_id: str) -> dict:
    return next(claim for claim in data["claims"] if claim["id"] == claim_id)


def _record_ref(data: dict, record_id: str) -> dict:
    return next(ref for ref in data["verifier_records"] if ref["id"] == record_id)


def _rewrite_record(repo: Path, data: dict, record_id: str, **changes: object) -> None:
    """Edit a record file and re-pin its hash, so only content rules apply."""

    ref = _record_ref(data, record_id)
    path = repo / ref["path"]
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(changes)
    payload = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    path.write_bytes(payload)
    ref["sha256"] = pm.pin(payload)


# The committed matrix -------------------------------------------------------


def test_committed_matrix_validates_and_markdown_is_fresh() -> None:
    view = pm.load_matrix(ROOT)
    pm.check_rendered(ROOT, view)
    assert view.claims and view.records


def test_both_verification_states_are_represented() -> None:
    view = pm.load_matrix(ROOT)
    assert {claim.verified for claim in view.claims} == {True, False}


def test_implemented_claims_carry_tests_and_passing_verifier_records() -> None:
    view = pm.load_matrix(ROOT)
    outcomes = {record.id: record.outcome for record in view.records}
    for claim in view.claims:
        if claim.status == "implemented":
            assert claim.tests and claim.code
            assert any(outcomes[record] in pm.PASSING_OUTCOMES for record in claim.verifier_records)


def test_kernel_tiling_claim_describes_the_unverified_cpu_toy() -> None:
    view = pm.load_matrix(ROOT)
    claim = next(claim for claim in view.claims if claim.id == "AE-C19")
    assert claim.status == "partial" and not claim.verified
    assert "CPU" in claim.summary and "toy" in claim.summary
    assert "libreevolve/problems/examples/kernel_tiling/validate.py" in claim.code
    assert "tests/benchmarks/test_kernel_tiling.py" in claim.tests
    assert any("hardware" in gap for gap in claim.gaps)
    assert any("compiler" in gap for gap in claim.gaps)
    row = next(line for line in pm.render_markdown(view).splitlines() if line.startswith("| AE-C19 |"))
    assert "| partial | unverified |" in row


@pytest.mark.parametrize(
    ("claim_id", "phrase"),
    [
        ("AE-C15", "#633"),
        ("AE-C15", "#626"),
        ("AE-C09", "soft"),
        ("AE-C08", "Distinct live model routes are unverified"),
        ("AE-C08", "unredacted"),
    ],
)
def test_known_open_gaps_stay_disclosed(claim_id: str, phrase: str) -> None:
    view = pm.load_matrix(ROOT)
    claim = next(claim for claim in view.claims if claim.id == claim_id)
    assert claim.status != "implemented"
    assert any(phrase in gap for gap in claim.gaps)


def test_crash_resume_awaiting_reverification_is_rendered_unverified() -> None:
    view = pm.load_matrix(ROOT)
    claim = next(claim for claim in view.claims if claim.id == "AE-C15")
    assert not claim.verified
    assert "| AE-C15 |" in pm.render_markdown(view)
    row = next(line for line in pm.render_markdown(view).splitlines() if line.startswith("| AE-C15 |"))
    assert "| unverified |" in row


def test_records_reference_merged_commits_when_history_is_available() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    view = pm.load_matrix(ROOT)
    for record in view.records:
        probe = subprocess.run(
            [git, "-C", str(ROOT), "cat-file", "-e", f"{record.merge_commit}^{{commit}}"],
            capture_output=True,
            check=False,
        )
        if probe.returncode != 0:
            pytest.skip("commit history is not available in this checkout (shallow clone)")
        merged = subprocess.run(
            [git, "-C", str(ROOT), "log", "-1", "--format=%s", record.merge_commit],
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"(#{record.subject_pr})" in merged.stdout


def test_cli_check_passes_on_the_repository(capsys: pytest.CaptureFixture[str]) -> None:
    assert pm.main(["--root", str(ROOT), "--check"]) == 0
    assert "claims" in capsys.readouterr().out


# Fail-closed rules on a copied repository ------------------------------------


def test_copy_of_repository_validates(repo: Path) -> None:
    pm.check_rendered(repo, pm.load_matrix(repo))


def test_missing_test_file_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["tests"].append("tests/core/test_does_not_exist.py")
    with pytest.raises(pm.ParityMatrixError, match="does not exist"):
        pm.validate_matrix(data, repo)


def test_undefined_test_node_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["tests"].append("tests/core/test_loop.py::test_no_such_function")
    with pytest.raises(pm.ParityMatrixError, match="not defined"):
        pm.validate_matrix(data, repo)


def test_undefined_test_method_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["tests"].append("tests/core/test_loop.py::_FakeLLM::test_no_such_method")
    with pytest.raises(pm.ParityMatrixError, match="method that is not defined"):
        pm.validate_matrix(data, repo)


def test_non_test_file_cannot_be_cited_as_a_test(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["tests"].append("libreevolve/core/loop.py")
    with pytest.raises(pm.ParityMatrixError, match="tests/"):
        pm.validate_matrix(data, repo)


def test_missing_code_path_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["code"].append("libreevolve/core/not_a_module.py")
    with pytest.raises(pm.ParityMatrixError, match="does not exist"):
        pm.validate_matrix(data, repo)


@pytest.mark.parametrize("bad", ["../outside.py", "/abs/loop.py", "libreevolve\\core\\loop.py", "./libreevolve"])
def test_paths_must_stay_relative_and_inside_the_repository(repo: Path, matrix_data: dict, bad: str) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["code"].append(bad)
    with pytest.raises(pm.ParityMatrixError):
        pm.validate_matrix(data, repo)


def test_implemented_without_tests_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C01")["tests"] = []
    with pytest.raises(pm.ParityMatrixError, match="lacks code or test evidence"):
        pm.validate_matrix(data, repo)


def test_implemented_without_verifier_record_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["status"] = "implemented"
    with pytest.raises(pm.ParityMatrixError, match="no passing independent verifier record"):
        pm.validate_matrix(data, repo)


def test_implemented_with_only_a_failed_record_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _rewrite_record(repo, data, "AE-V05", outcome="failed")
    with pytest.raises(pm.ParityMatrixError, match="no passing independent verifier record"):
        pm.validate_matrix(data, repo)


def test_failed_record_leaves_a_partial_claim_unverified(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _rewrite_record(repo, data, "AE-V08", outcome="failed")
    view = pm.validate_matrix(data, repo)
    assert not next(claim for claim in view.claims if claim.id == "AE-C03").verified


def test_partial_without_gap_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["gaps"] = []
    with pytest.raises(pm.ParityMatrixError, match="lists no known gap"):
        pm.validate_matrix(data, repo)


def test_not_implemented_cannot_cite_a_passing_record(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    claim = _claim(data, "AE-C19")
    claim["status"] = "not_implemented"
    claim["verifier_records"] = ["AE-V05"]
    with pytest.raises(pm.ParityMatrixError, match="not_implemented"):
        pm.validate_matrix(data, repo)


def test_unknown_verifier_record_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["verifier_records"] = ["AE-V99"]
    with pytest.raises(pm.ParityMatrixError, match="unknown verifier record"):
        pm.validate_matrix(data, repo)


def test_edited_record_without_repinning_fails_the_hash(repo: Path, matrix_data: dict) -> None:
    path = repo / _record_ref(matrix_data, "AE-V01")["path"]
    path.write_text(path.read_text(encoding="utf-8").replace('"passed"', '"failed"'), encoding="utf-8")
    with pytest.raises(pm.ParityMatrixError, match="hash mismatch"):
        pm.validate_matrix(copy.deepcopy(matrix_data), repo)


def test_crlf_checkout_keeps_the_same_hash(repo: Path, matrix_data: dict) -> None:
    path = repo / _record_ref(matrix_data, "AE-V01")["path"]
    path.write_bytes(_as_crlf(path.read_bytes()))
    pm.validate_matrix(copy.deepcopy(matrix_data), repo)


def test_already_crlf_record_hashes_to_the_canonical_pin(matrix_data: dict) -> None:
    ref = _record_ref(matrix_data, "AE-V01")
    raw = (ROOT / ref["path"]).read_bytes()
    lf = raw.replace(b"\r\n", b"\n")
    crlf = _as_crlf(raw)
    assert b"\r\r" not in crlf and b"\r\r" not in _as_crlf(crlf)
    assert pm.pin(raw) == pm.pin(lf) == pm.pin(crlf) == pm.pin(_as_crlf(crlf)) == ref["sha256"]


def test_missing_record_file_fails(repo: Path, matrix_data: dict) -> None:
    (repo / _record_ref(matrix_data, "AE-V01")["path"]).unlink()
    with pytest.raises(pm.ParityMatrixError, match="does not exist"):
        pm.validate_matrix(copy.deepcopy(matrix_data), repo)


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"merge_commit": "a8b648d7"}, "git:"),
        ({"merge_commit": "a8b648d7e07d5afd85b63328926e37b1170d179d"}, "git:"),  # pragma: allowlist secret
        ({"subject_pr": 0}, "positive integer"),
        ({"subject_pr": True}, "positive integer"),
        ({"outcome": "pending"}, "outcome"),
        ({"kind": "self_review"}, "kind"),
        ({"checks": []}, "must not be empty"),
        ({"does_not_show": []}, "must not be empty"),
        ({"checked_heads": ["xyz"]}, "checked_heads"),
        ({"id": "AE-V02"}, "does not match"),
        ({"schema": "libreevolve.parity_verifier_record.v0"}, "schema"),
    ],
)
def test_malformed_record_content_fails(repo: Path, matrix_data: dict, changes: dict, match: str) -> None:
    data = copy.deepcopy(matrix_data)
    _rewrite_record(repo, data, "AE-V01", **changes)
    with pytest.raises(pm.ParityMatrixError, match=match):
        pm.validate_matrix(data, repo)


def test_uncited_record_fails(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    for claim in data["claims"]:
        claim["verifier_records"] = [rid for rid in claim["verifier_records"] if rid != "AE-V02"]
    with pytest.raises(pm.ParityMatrixError, match="not cited"):
        pm.validate_matrix(data, repo)


@pytest.mark.parametrize(
    "text",
    [
        "Checked by someone at person@example.org.",
        "Ran from /home/user/checkout.",
        "Ran from C:\\work\\checkout.",
        "Reached build-box.internal over the relay.",
        "Key sk-abcdefghijklmnop leaked.",
    ],
)
def test_private_details_are_refused(repo: Path, matrix_data: dict, text: str) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["gaps"].append(text)
    with pytest.raises(pm.ParityMatrixError, match="contains"):
        pm.validate_matrix(data, repo)


def test_unexpected_or_missing_keys_fail(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["verified"] = True
    with pytest.raises(pm.ParityMatrixError, match="unexpected"):
        pm.validate_matrix(data, repo)
    data = copy.deepcopy(matrix_data)
    del _claim(data, "AE-C05")["gaps"]
    with pytest.raises(pm.ParityMatrixError, match="missing"):
        pm.validate_matrix(data, repo)


def test_unknown_status_and_duplicate_or_unsorted_ids_fail(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["status"] = "verified"
    with pytest.raises(pm.ParityMatrixError, match="status"):
        pm.validate_matrix(data, repo)
    data = copy.deepcopy(matrix_data)
    data["claims"][1]["id"] = data["claims"][0]["id"]
    with pytest.raises(pm.ParityMatrixError, match="duplicate|sorted"):
        pm.validate_matrix(data, repo)
    data = copy.deepcopy(matrix_data)
    data["claims"].reverse()
    with pytest.raises(pm.ParityMatrixError, match="sorted"):
        pm.validate_matrix(data, repo)


def test_stale_markdown_fails_and_write_repairs_it(repo: Path) -> None:
    markdown = repo / pm.MARKDOWN_PATH
    markdown.write_text(markdown.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    with pytest.raises(pm.ParityMatrixError, match="stale"):
        pm.check_rendered(repo, pm.load_matrix(repo))
    assert pm.main(["--root", str(repo), "--check"]) == 1
    assert pm.main(["--root", str(repo), "--write"]) == 0
    assert pm.main(["--root", str(repo), "--check"]) == 0


def test_crlf_markdown_checkout_is_not_stale(repo: Path) -> None:
    markdown = repo / pm.MARKDOWN_PATH
    markdown.write_bytes(_as_crlf(markdown.read_bytes()))
    pm.check_rendered(repo, pm.load_matrix(repo))


def test_render_is_deterministic_and_escapes_table_cells(repo: Path, matrix_data: dict) -> None:
    data = copy.deepcopy(matrix_data)
    _claim(data, "AE-C05")["capability"] = "Diff | rewrite"
    view = pm.validate_matrix(data, repo)
    first = pm.render_markdown(view)
    assert first == pm.render_markdown(view)
    assert "Diff \\| rewrite" in first
    assert "\r" not in first


def test_module_runs_as_a_script() -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-m", "libreevolve.tools.parity_matrix", "--root", str(ROOT), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
