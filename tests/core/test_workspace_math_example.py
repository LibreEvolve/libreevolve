"""Offline tests for the multi-file ``workspace_math`` example (#259).

They cover loading the package seed with its JSON and binary assets,
cross-platform byte identity, a two-file mutation that is applied and scored
(directly and through the offline ``evolve`` loop), rejection of edits to
immutable, reserved or out-of-workspace paths, the per-file EVOLVE-BLOCK
skeleton, and scoring under the independent reference verifier. No test makes
a model request.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.candidate import (
    CandidateWorkspace,
    apply_workspace_mutation,
    extract_evolve_skeleton,
    validate_evolve_blocks,
    validate_skeleton_preserved,
)
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.loop import evolve
from libreevolve.core.reference_verifier import (
    STATUS_COMPLETED,
    pin_reference_bundle,
    run_reference_verification,
)
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.problems.loader import load_problem
from tests.core.test_loop_characterization import _FakeLLM

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "libreevolve" / "problems" / "examples" / "workspace_math"
BASELINE = EXAMPLE / "initial_programs" / "baseline"
SOURCE_SETUP = EXAMPLE / "source_setup" / "fixture_lib_v1"
ASSET_BYTES = b"\xffLESTATIC\n"
ASSET_SHA256 = hashlib.sha256(ASSET_BYTES).hexdigest()
TEXT_MEMBERS = ("data/config.json", "main.py", "pkg/__init__.py", "pkg/helpers.py")
EVOLVABLE = ("main.py", "pkg/helpers.py")

_SPEC = importlib.util.spec_from_file_location("workspace_math_validate", EXAMPLE / "validate.py")
assert _SPEC is not None and _SPEC.loader is not None
validator = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validator)

# Edits both evolvable files together: the helper now returns 42 and main
# stops adding one, so the answer and the helper dependency both still hold.
MULTI_FILE_MUTATION = """<<<FILE pkg/helpers.py
<<<SEARCH
    return int(config["base"]) + int(config["asset_offset"])
===
    return int(config["base"]) + int(config["asset_offset"]) + 1
>>>REPLACE
>>>FILE
<<<FILE main.py
<<<SEARCH
    return base_value() + 1
===
    return base_value()
>>>REPLACE
>>>FILE"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def problem():
    return load_problem(EXAMPLE)


@pytest.fixture
def seed(problem) -> CandidateWorkspace:
    return problem.initial_workspaces[0]


# --- loading and byte identity (a) -----------------------------------------


def test_loads_multi_file_package_seed_with_assets(problem, seed):
    assert problem.name == "workspace_math"
    assert len(problem.initial_workspaces) == 1
    assert seed.primary_file == "main.py"
    assert tuple(sorted(seed.files)) == TEXT_MEMBERS
    assert seed.allowed_reserved_paths == frozenset()
    assert problem.initial_workspace_policy["source"] == "seed_policy.yaml"
    assert problem.initial_workspace_policy["primary_file"] == "main.py"
    (static,) = seed.static_files
    assert static["path"] == "assets/offset.bin"
    assert static["kind"] == "binary"
    assert static["mutation_policy"] == "immutable"
    assert static["sha256"] == ASSET_SHA256
    assert static["bytes"] == len(ASSET_BYTES)
    (skipped,) = problem.initial_workspace_skipped
    assert skipped["reason"] == "non_utf8_seed_workspace_file"
    assert skipped["sha256"] == ASSET_SHA256
    assert problem.seed_pins[0].sha256 == workspace_sha256(seed)


def test_binary_asset_is_tiny_and_byte_exact():
    asset = BASELINE / "assets" / "offset.bin"
    assert asset.read_bytes() == ASSET_BYTES
    assert asset.stat().st_size <= 64
    # A newline byte inside the asset is what line-ending conversion would
    # corrupt, which is why .gitattributes must mark it binary.
    assert b"\n" in ASSET_BYTES


def test_text_members_are_stored_with_lf_only():
    for rel in TEXT_MEMBERS:
        assert b"\r" not in (BASELINE / rel).read_bytes(), rel


def test_gitattributes_mark_asset_binary_and_text_lf():
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs a git checkout")
    rel_asset = "libreevolve/problems/examples/workspace_math/initial_programs/baseline/assets/offset.bin"
    rel_text = "libreevolve/problems/examples/workspace_math/initial_programs/baseline/data/config.json"
    out = subprocess.run(
        ["git", "check-attr", "binary", "text", "eol", "--", rel_asset, rel_text],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    attrs = {(line.split(": ")[0], line.split(": ")[1]): line.split(": ")[2] for line in out}
    assert attrs[(rel_asset, "binary")] == "set"
    assert attrs[(rel_asset, "text")] == "unset"
    assert attrs[(rel_asset, "eol")] == "unset"
    assert attrs[(rel_text, "text")] == "set"
    assert attrs[(rel_text, "eol")] == "lf"


def test_crlf_checkout_loads_byte_identical_workspace(tmp_path, seed):
    """A checkout whose text files got CRLF endings loads the same workspace."""
    copy = tmp_path / "workspace_math"
    shutil.copytree(EXAMPLE, copy)
    for path in copy.rglob("*"):
        if path.is_file() and path.suffix != ".bin":
            data = path.read_bytes()
            path.write_bytes(data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    loaded = load_problem(copy).initial_workspaces[0]
    assert loaded.files == seed.files
    assert workspace_sha256(loaded) == workspace_sha256(seed)
    assert loaded.static_files[0]["sha256"] == ASSET_SHA256
    materialized = tmp_path / "out"
    loaded.materialize(materialized)
    assert (materialized / "assets" / "offset.bin").read_bytes() == ASSET_BYTES
    for rel in TEXT_MEMBERS:
        assert (materialized / rel).read_bytes() == (BASELINE / rel).read_bytes()


def test_codebase_integration_hashes_match_files():
    record = yaml.safe_load((EXAMPLE / "codebase_integration.yaml").read_text(encoding="utf-8"))
    upstream = record["upstream_release_artifact"]
    assert _sha256(EXAMPLE / upstream["path"]) == upstream["sha256"]
    for item in record["pre_marker_source_sha256"]:
        assert _sha256(SOURCE_SETUP / item["path"]) == item["sha256"], item["path"]
    for item in record["copied_static_asset_source_identity"]:
        assert _sha256(EXAMPLE / item["source_root"] / item["path"]) == item["sha256"]
        assert _sha256(BASELINE / item["path"]) == item["sha256"]
    files = sorted(p for p in BASELINE.rglob("*") if p.is_file())
    assert record["codebase_scale_fixture"]["file_count"] == len(files)


def test_baseline_is_source_setup_plus_marker_lines_only():
    record = yaml.safe_load((EXAMPLE / "codebase_integration.yaml").read_text(encoding="utf-8"))
    markers = 0
    for item in record["pre_marker_source_sha256"]:
        lines = (BASELINE / item["path"]).read_text(encoding="utf-8").splitlines(keepends=True)
        kept = [line for line in lines if not line.lstrip().startswith("# EVOLVE-BLOCK-")]
        markers += len(lines) - len(kept)
        assert "".join(kept) == (SOURCE_SETUP / item["path"]).read_text(encoding="utf-8")
    assert markers == record["marker_added_setup_diff"]["markers_added"]
    assert len(record["pre_marker_source_sha256"]) == record["marker_added_setup_diff"]["files_changed"]


# --- seed validation and multi-file scoring (b) ----------------------------


def test_seed_validates_through_cascade_evaluator(problem, seed):
    preflight_evaluator_contracts(problem)
    result = CascadeEvaluator(problem).evaluate(seed, None)
    assert result.metrics == {"score": 1.0, "is_valid": True}


def test_multi_file_mutation_is_applied_and_scored(problem, seed):
    child, error = apply_workspace_mutation(
        seed, MULTI_FILE_MUTATION, "diff", editable_paths=EVOLVABLE
    )
    assert error is None
    assert child.files["main.py"] != seed.files["main.py"]
    assert child.files["pkg/helpers.py"] != seed.files["pkg/helpers.py"]
    assert child.files["data/config.json"] == seed.files["data/config.json"]
    assert child.static_files == seed.static_files
    result = CascadeEvaluator(problem).evaluate(child, None)
    assert result.metrics == {"score": 1.0, "is_valid": True}


def test_validator_rejects_edit_that_drops_helper_dependency(problem, seed):
    mutation = "<<<FILE main.py\n<<<SEARCH\n    return base_value() + 1\n===\n    return 42\n>>>REPLACE\n>>>FILE"
    child, error = apply_workspace_mutation(seed, mutation, "diff")
    assert error is None
    result = CascadeEvaluator(problem).evaluate(child, None)
    assert result.metrics == {"score": 0.0, "is_valid": False}


def test_offline_evolve_applies_and_scores_multi_file_child(tmp_path):
    problem = load_problem(EXAMPLE)
    config = _build_config(problem, max_generations=1, seed=1234)
    config.mutation_mode = "diff"
    config.log_dir = str(tmp_path / "runs")
    llm = _FakeLLM(responses=(MULTI_FILE_MUTATION,))
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    assert best is not None and best.fitness == 1.0
    assert len(llm.call_history) == 1
    run_dir = tmp_path / "runs" / problem.name
    rows = [json.loads(line) for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()]
    children = [row for row in rows if row["generation"] == 1]
    assert children, "the scripted mutation must produce an evaluated child"
    child = children[0]
    assert child["fitness"] == 1.0
    assert "return base_value()\n" in child["files"]["main.py"]
    assert '["asset_offset"]) + 1\n' in child["files"]["pkg/helpers.py"]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"]["status"] == "completed"
    assert (run_dir / "best_workspace" / "assets" / "offset.bin").read_bytes() == ASSET_BYTES


# --- rejected edits (c) -----------------------------------------------------


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        pytest.param(
            "<<<FILE assets/offset.bin\n<<<SEARCH\nx\n===\ny\n>>>REPLACE\n>>>FILE",
            "assets/offset.bin:static_member_immutable",
            id="text-edit-binary-asset",
        ),
        pytest.param(
            "<<<FILE STATIC assets/offset.bin\nAAAA\n>>>FILE",
            "assets/offset.bin:static_member_immutable",
            id="replace-binary-asset",
        ),
        pytest.param(
            "<<<FILE MOVE assets/offset.bin -> assets/other.bin\n>>>FILE",
            "assets/offset.bin:static_member_immutable",
            id="move-binary-asset",
        ),
        pytest.param(
            "<<<FILE CREATE .hidden/x.py\nx = 1\n>>>FILE",
            ".hidden/x.py:unsafe_path",
            id="reserved-dot-path",
        ),
        pytest.param(
            "<<<FILE CREATE pkg/__pycache__/helpers.py\nx = 1\n>>>FILE",
            "pkg/__pycache__/helpers.py:unsafe_path",
            id="reserved-pycache-path",
        ),
        pytest.param(
            "<<<FILE CREATE ../validate.py\nx = 1\n>>>FILE",
            "../validate.py:unsafe_path",
            id="evaluator-outside-workspace",
        ),
        pytest.param(
            "<<<FILE DELETE pkg/helpers.py\n>>>FILE",
            "pkg/helpers.py:skeleton_violation:fixed_skeleton_file_deleted",
            id="delete-evolvable-file",
        ),
        pytest.param(
            "<<<FILE main.py\n<<<SEARCH\nfrom pkg.helpers import base_value\n===\n"
            "from pkg.helpers import base_value as b\n>>>REPLACE\n>>>FILE",
            "main.py:skeleton_violation:search_outside_evolve_blocks",
            id="edit-outside-evolve-block",
        ),
        pytest.param(
            '<<<FILE data/config.json\n<<<SEARCH\n"base": 40\n===\n"base": 41\n>>>REPLACE\n>>>FILE',
            "data/config.json:untouched_file_violation:modified",
            id="edit-json-resource",
        ),
    ],
)
def test_edits_to_immutable_or_reserved_paths_are_rejected(seed, mutation, expected):
    child, error = apply_workspace_mutation(seed, mutation, "diff", editable_paths=EVOLVABLE)
    assert error == expected
    assert child is seed


def test_json_resource_edit_scores_invalid_without_editable_paths(problem, seed):
    mutation = '<<<FILE data/config.json\n<<<SEARCH\n"base": 40\n===\n"base": 41\n>>>REPLACE\n>>>FILE'
    child, error = apply_workspace_mutation(seed, mutation, "diff")
    assert error is None
    result = CascadeEvaluator(problem).evaluate(child, None)
    assert result.metrics == {"score": 0.0, "is_valid": False}


# --- EVOLVE-BLOCK skeleton per file (d) ------------------------------------


@pytest.mark.parametrize("rel", EVOLVABLE)
def test_each_evolvable_file_has_valid_skeleton(seed, rel):
    text = seed.files[rel]
    assert validate_evolve_blocks(text, path=rel) is None
    skeleton = extract_evolve_skeleton(text, path=rel)
    assert skeleton is not None and len(skeleton.block_names) == 1


@pytest.mark.parametrize("rel", ("data/config.json", "pkg/__init__.py"))
def test_resource_files_have_no_evolve_blocks(seed, rel):
    assert extract_evolve_skeleton(seed.files[rel], path=rel) is None


@pytest.mark.parametrize("rel", EVOLVABLE)
def test_multi_file_mutation_preserves_each_skeleton(seed, rel):
    child, error = apply_workspace_mutation(seed, MULTI_FILE_MUTATION, "diff")
    assert error is None
    assert child.files[rel] != seed.files[rel]
    assert validate_skeleton_preserved(seed.files[rel], child.files[rel], path=rel) is None


@pytest.mark.parametrize("rel", EVOLVABLE)
def test_fixed_text_change_breaks_each_skeleton(seed, rel):
    original = seed.files[rel]
    changed = original.replace("from ", "from  ", 1)
    assert changed != original
    assert (
        validate_skeleton_preserved(original, changed, path=rel)
        == "skeleton_violation:fixed_text_changed"
    )


# --- independent reference verifier (e) ------------------------------------


@pytest.fixture
def reference_pin(tmp_path: Path):
    """A two-module bundle: ``verify.py`` imports the scorer from ``validate.py``."""
    bundle = tmp_path / "workspace_math_reference"
    bundle.mkdir()
    shutil.copyfile(EXAMPLE / "validate.py", bundle / "validate.py")
    (bundle / "verify.py").write_bytes(
        b"from validate import reference_cases, reference_score  # noqa: F401\n"
    )
    return pin_reference_bundle(bundle)


def _reference(workspace: CandidateWorkspace, pin):
    return run_reference_verification(
        workspace, pin, entrypoint="solve",
        candidate_timeout_sec=30.0, verifier_timeout_sec=30.0,
    )


def test_reference_verifier_scores_multi_module_seed(seed, reference_pin):
    result = _reference(seed, reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True and result.score == 1.0
    assert result.case_count == len(validator.REFERENCE_CASES) >= 1
    assert result.metrics["passed"] == result.case_count
    # The harness runs with -B: no bytecode may appear in the pinned bundle.
    assert not list(reference_pin.root.rglob("__pycache__"))


def test_reference_verifier_scores_multi_file_child(seed, reference_pin):
    child, error = apply_workspace_mutation(seed, MULTI_FILE_MUTATION, "diff")
    assert error is None
    result = _reference(child, reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True and result.score == 1.0


def test_reference_verifier_reports_wrong_answer(seed, reference_pin):
    mutation = "<<<FILE main.py\n<<<SEARCH\n    return base_value() + 1\n===\n    return base_value()\n>>>REPLACE\n>>>FILE"
    child, error = apply_workspace_mutation(seed, mutation, "diff")
    assert error is None
    result = _reference(child, reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is False and result.score == 0.0
    assert result.metrics["passed"] == 0


def test_reference_score_handles_unexpected_payloads():
    cases = validator.reference_cases("unused")
    assert validator.reference_score("unused", cases, [42] * len(cases))["is_valid"] is True
    for bad_cases, outputs in ((cases, []), (cases, None), (["x"], [42]), (cases, [42.0] * len(cases))):
        assert validator.reference_score("unused", bad_cases, outputs)["is_valid"] is False


# --- owner-reported invalid workspaces must be refused (#259 follow-up) -----

BROKEN_INIT = 'raise ValueError("broken package")\n'
BOOL_OFFSET_CONFIG = '{"label": "workspace_math", "base": 40, "asset_offset": true}\n'


def _invalid_workspaces(seed: CandidateWorkspace) -> dict[str, tuple[CandidateWorkspace, str]]:
    files = dict(seed.files)
    broken = dict(files, **{"pkg/__init__.py": BROKEN_INIT})
    missing = {path: text for path, text in files.items() if path != "pkg/__init__.py"}
    bool_offset = dict(files, **{"data/config.json": BOOL_OFFSET_CONFIG})
    make = lambda f: CandidateWorkspace(f, seed.primary_file, static_files=seed.static_files)  # noqa: E731
    return {
        "broken_package_init": (make(broken), "real_import_failed"),
        "missing_package_init": (make(missing), "missing_file"),
        "bool_asset_offset": (make(bool_offset), "resource_changed"),
    }


INVALID_CASES = ("broken_package_init", "missing_package_init", "bool_asset_offset")


@pytest.mark.parametrize("case", INVALID_CASES)
def test_invalid_workspace_scores_zero_through_cascade(problem, seed, case):
    workspace, _reason = _invalid_workspaces(seed)[case]
    result = CascadeEvaluator(problem).evaluate(workspace, None)
    assert result.metrics == {"score": 0.0, "is_valid": False}


@pytest.mark.parametrize("case", INVALID_CASES)
def test_invalid_workspace_has_typed_reason(tmp_path, seed, case):
    workspace, reason = _invalid_workspaces(seed)[case]
    root = tmp_path / "ws"
    workspace.materialize(root)
    assert validator.check_workspace(root) == reason
    assert validator.evaluate("", str(root)) == {"score": 0.0, "is_valid": False}


def test_valid_workspaces_have_no_rejection_reason(tmp_path, seed):
    child, error = apply_workspace_mutation(seed, MULTI_FILE_MUTATION, "diff")
    assert error is None
    for index, workspace in enumerate((seed, child)):
        root = tmp_path / f"ws{index}"
        workspace.materialize(root)
        assert validator.check_workspace(root) is None
        assert validator.evaluate("", str(root)) == {"score": 1.0, "is_valid": True}


def test_validator_leaves_no_candidate_modules_imported(tmp_path, seed):
    import sys

    root = tmp_path / "ws"
    seed.materialize(root)
    before = {name for name in sys.modules if name == "pkg" or name.startswith("pkg.")}
    assert validator.evaluate("", str(root))["is_valid"] is True
    after = {name for name in sys.modules if name == "pkg" or name.startswith("pkg.")}
    assert after == before
    assert str(root) not in sys.path


def test_reference_verifier_rejects_broken_package(seed, reference_pin):
    workspace, _reason = _invalid_workspaces(seed)["broken_package_init"]
    result = _reference(workspace, reference_pin)
    assert result.status != STATUS_COMPLETED or result.is_valid is False
    assert result.reason == "candidate_failed"


def test_broken_package_seed_is_not_exported_as_winner(tmp_path):
    """The owner's reproduction: a broken package as the sole seed."""
    copy = tmp_path / "workspace_math"
    shutil.copytree(EXAMPLE, copy)
    (copy / "initial_programs" / "baseline" / "pkg" / "__init__.py").write_text(
        BROKEN_INIT, encoding="utf-8", newline="\n"
    )
    problem = load_problem(copy)
    config = _build_config(problem, max_generations=1, seed=1234)
    config.mutation_mode = "diff"
    config.log_dir = str(tmp_path / "runs")
    # The scripted edit keeps the broken initializer, so no candidate is valid.
    llm = _FakeLLM(responses=(MULTI_FILE_MUTATION,))
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    assert best is None
    run_dir = tmp_path / "runs" / problem.name
    rows = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert rows, "the broken seed must still be evaluated and recorded"
    for row in rows:
        assert row["metrics"] == {"score": 0.0, "is_valid": False}
        assert row["fitness"] <= 0.0
    assert not (run_dir / "best_workspace").exists()
