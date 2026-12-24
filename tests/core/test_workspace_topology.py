"""Transactional workspace topology: create, delete, rename and primary switch.

All tests are offline and touch only ``tmp_path``.
"""

from __future__ import annotations

import base64
import unicodedata
from pathlib import Path

import pytest

from libreevolve.core import candidate as candidate_module
from libreevolve.core.candidate import (
    CandidateMaterializationError,
    CandidateWorkspace,
    WorkspaceTopologyOp,
    apply_workspace_mutation,
    apply_workspace_topology,
    candidate_path_collision_key,
    commit_workspace_topology,
    find_candidate_path_collision,
    verify_materialized_workspace,
)

NFC_NAME = unicodedata.normalize("NFC", "café.py")
NFD_NAME = unicodedata.normalize("NFD", "café.py")
BLOCKED = (
    "def keep():\n    return 0\n"
    "# EVOLVE-BLOCK-START solve\n"
    "x = 1\n"
    "# EVOLVE-BLOCK-END\n"
)


def _workspace(**extra: str) -> CandidateWorkspace:
    files = {"main.py": "print('main')\n", "helper.py": "VALUE = 1\n"}
    files.update(extra)
    return CandidateWorkspace(files=files, primary_file="main.py")


def _snapshot(workspace: CandidateWorkspace) -> tuple[dict[str, str], str]:
    return dict(workspace.files), workspace.primary_file


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _siblings(root: Path) -> list[str]:
    return sorted(entry.name for entry in root.parent.iterdir() if entry.name != root.name)


# --- portable collision keys -------------------------------------------------


def test_collision_key_folds_case_and_unicode_normalization():
    assert NFC_NAME != NFD_NAME
    assert candidate_path_collision_key(NFC_NAME) == candidate_path_collision_key(NFD_NAME)
    assert candidate_path_collision_key("Src/Main.PY") == candidate_path_collision_key(
        "src/main.py"
    )
    assert candidate_path_collision_key("Straße.py") == candidate_path_collision_key(
        "strasse.py"
    )
    key = candidate_path_collision_key("CAFÉ.py")
    assert key == unicodedata.normalize("NFC", key)
    assert candidate_path_collision_key("a.py") != candidate_path_collision_key("b.py")


def test_collision_key_rejects_non_strings():
    with pytest.raises(ValueError):
        candidate_path_collision_key(b"main.py")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["README.md", "readme.md"], ("README.md", "readme.md", "case_or_normalization")),
        ([NFC_NAME, NFD_NAME], (NFC_NAME, NFD_NAME, "case_or_normalization")),
        (["Src/a.py", "src/b.py"], ("Src/a.py", "src/b.py", "case_or_normalization")),
        (["pkg", "pkg/mod.py"], ("pkg", "pkg/mod.py", "file_directory")),
        (["pkg/mod.py", "PKG"], ("pkg/mod.py", "PKG", "file_directory")),
        (["a/B", "a/b/c.py"], ("a/B", "a/b/c.py", "file_directory")),
    ],
)
def test_find_candidate_path_collision_reports_portable_conflicts(paths, expected):
    assert find_candidate_path_collision(paths) == expected


def test_find_candidate_path_collision_allows_distinct_and_duplicate_paths():
    assert find_candidate_path_collision(["main.py", "main.py", "pkg/a.py", "pkg/b.py"]) is None
    assert find_candidate_path_collision([]) is None
    with pytest.raises(ValueError):
        find_candidate_path_collision("main.py")


# --- typed op validation -----------------------------------------------------


def test_topology_op_constructors_and_field_validation():
    assert WorkspaceTopologyOp.create("a.py", "x").content == "x"
    assert WorkspaceTopologyOp.rename("a.py", "b.py").target == "b.py"
    with pytest.raises(ValueError, match="Unknown"):
        WorkspaceTopologyOp("copy", "a.py")
    with pytest.raises(ValueError, match="target"):
        WorkspaceTopologyOp("rename", "a.py")
    with pytest.raises(ValueError, match="no target"):
        WorkspaceTopologyOp("delete", "a.py", target="b.py")
    with pytest.raises(ValueError, match="content"):
        WorkspaceTopologyOp("create", "a.py")
    with pytest.raises(ValueError, match="no content"):
        WorkspaceTopologyOp("primary", "a.py", content="x")
    with pytest.raises(ValueError, match="string"):
        WorkspaceTopologyOp("delete", 3)  # type: ignore[arg-type]


def test_apply_topology_rejects_untyped_inputs():
    workspace = _workspace()
    with pytest.raises(ValueError):
        apply_workspace_topology(workspace, [("delete", "helper.py")])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        apply_workspace_topology({"main.py": ""}, [])  # type: ignore[arg-type]
    assert apply_workspace_topology(workspace, []) == (workspace, "topology:empty_transaction")


# --- in-memory transactions ---------------------------------------------------


def test_create_delete_rename_and_primary_switch_in_one_transaction():
    workspace = _workspace()
    child, err = apply_workspace_topology(
        workspace,
        [
            WorkspaceTopologyOp.create("pkg/new_main.py", "print('new')\n"),
            WorkspaceTopologyOp.rename("helper.py", "pkg/helper.py"),
            WorkspaceTopologyOp.delete("main.py"),
            WorkspaceTopologyOp.primary("pkg/new_main.py"),
        ],
    )
    assert err is None
    assert child.primary_file == "pkg/new_main.py"
    assert child.files == {"pkg/new_main.py": "print('new')\n", "pkg/helper.py": "VALUE = 1\n"}
    assert _snapshot(workspace) == (
        {"main.py": "print('main')\n", "helper.py": "VALUE = 1\n"},
        "main.py",
    )


def test_renaming_primary_carries_primary_and_chains_run_in_order():
    workspace = _workspace()
    child, err = apply_workspace_topology(
        workspace,
        [WorkspaceTopologyOp.rename("main.py", "a.py"), WorkspaceTopologyOp.rename("a.py", "b.py")],
    )
    assert err is None
    assert child.primary_file == "b.py"
    assert sorted(child.files) == ["b.py", "helper.py"]


def test_case_only_rename_is_allowed():
    child, err = apply_workspace_topology(
        _workspace(), [WorkspaceTopologyOp.rename("helper.py", "Helper.py")]
    )
    assert err is None
    assert sorted(child.files) == ["Helper.py", "main.py"]


def test_failure_in_last_step_rolls_back_every_earlier_step():
    workspace = _workspace()
    before = _snapshot(workspace)
    result, err = apply_workspace_topology(
        workspace,
        [
            WorkspaceTopologyOp.create("new.py", "n = 1\n"),
            WorkspaceTopologyOp.rename("helper.py", "lib/helper.py"),
            WorkspaceTopologyOp.primary("new.py"),
            WorkspaceTopologyOp.delete("missing.py"),
        ],
    )
    assert err == "missing.py:missing_source"
    assert result is workspace
    assert _snapshot(workspace) == before


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        ([WorkspaceTopologyOp.create("helper.py", "")], "helper.py:target_exists"),
        ([WorkspaceTopologyOp.create("HELPER.py", "")], "HELPER.py:host_path_collision"),
        ([WorkspaceTopologyOp.create("main.py/x.py", "")], "main.py/x.py:host_path_collision"),
        ([WorkspaceTopologyOp.rename("helper.py", "MAIN.PY")], "MAIN.PY:host_path_collision"),
        ([WorkspaceTopologyOp.rename("helper.py", "main.py")], "main.py:target_exists"),
        ([WorkspaceTopologyOp.rename("gone.py", "x.py")], "gone.py:missing_source"),
        ([WorkspaceTopologyOp.rename("helper.py", "helper.py")], "helper.py:no_valid_changes"),
        ([WorkspaceTopologyOp.delete("main.py")], "main.py:primary_deleted_requires_primary"),
        ([WorkspaceTopologyOp.primary("gone.py")], "gone.py:missing_primary"),
        (
            [WorkspaceTopologyOp.primary("main.py"), WorkspaceTopologyOp.primary("helper.py")],
            "primary:duplicate_primary_section",
        ),
        ([WorkspaceTopologyOp.create("../escape.py", "")], "../escape.py:unsafe_path"),
        ([WorkspaceTopologyOp.primary("main.py")], "no_valid_changes"),
        (
            [
                WorkspaceTopologyOp.rename("helper.py", "tmp.py"),
                WorkspaceTopologyOp.rename("tmp.py", "helper.py"),
            ],
            "no_valid_changes",
        ),
    ],
)
def test_rejected_transactions_return_original_workspace(ops, expected):
    workspace = _workspace()
    before = _snapshot(workspace)
    result, err = apply_workspace_topology(workspace, ops)
    assert err == expected
    assert result is workspace
    assert _snapshot(workspace) == before


def test_nfd_spelled_create_targets_existing_nfc_file():
    workspace = _workspace(**{NFC_NAME: "x = 1\n"})
    result, err = apply_workspace_topology(workspace, [WorkspaceTopologyOp.create(NFD_NAME, "")])
    assert err == f"{NFC_NAME}:target_exists"
    assert result is workspace


def test_delete_then_case_variant_create_is_a_portable_replacement():
    workspace = _workspace()
    child, err = apply_workspace_topology(
        workspace,
        [WorkspaceTopologyOp.delete("helper.py"), WorkspaceTopologyOp.create("HELPER.py", "v = 2\n")],
    )
    assert err is None
    assert sorted(child.files) == ["HELPER.py", "main.py"]


def test_cannot_delete_last_file():
    workspace = CandidateWorkspace.from_code("x = 1\n")
    result, err = apply_workspace_topology(workspace, [WorkspaceTopologyOp.delete("main.py")])
    assert err == "main.py:cannot_delete_last_file"
    assert result is workspace


def test_evolve_block_files_cannot_be_deleted_or_renamed():
    workspace = _workspace(**{"solver.py": BLOCKED})
    _result, err = apply_workspace_topology(workspace, [WorkspaceTopologyOp.delete("solver.py")])
    assert err == "solver.py:skeleton_violation:fixed_skeleton_file_deleted"
    _result, err = apply_workspace_topology(
        workspace, [WorkspaceTopologyOp.rename("solver.py", "other.py")]
    )
    assert err == "solver.py:skeleton_violation:fixed_skeleton_file_moved"


def test_created_files_must_have_well_formed_evolve_blocks():
    workspace = _workspace()
    result, err = apply_workspace_topology(
        workspace, [WorkspaceTopologyOp.create("bad.py", "# EVOLVE-BLOCK-START a\nx = 1\n")]
    )
    assert err is not None and err.startswith("bad.py:malformed_evolve_blocks")
    assert result is workspace


def test_static_members_are_not_topology_targets():
    payload = base64.b64encode(b"\x00\x01").decode("ascii")
    workspace = CandidateWorkspace(
        files={"main.py": "x = 1\n"},
        primary_file="main.py",
        static_files=(
            {
                "path": "data.bin",
                "kind": "binary",
                "mutation_policy": "llm_editable",
                "source_kind": "generated_artifact",
                "content_b64": payload,
                "sha256": __import__("hashlib").sha256(b"\x00\x01").hexdigest(),
                "bytes": 2,
            },
        ),
    )
    _result, err = apply_workspace_topology(workspace, [WorkspaceTopologyOp.create("DATA.bin", "")])
    assert err == "DATA.bin:static_member_topology_not_supported"
    _result, err = apply_workspace_topology(
        workspace,
        [WorkspaceTopologyOp.create("a.py", ""), WorkspaceTopologyOp.rename("a.py", "data.bin")],
    )
    assert err == "data.bin:static_member_topology_not_supported"


# --- CREATE file-section header ----------------------------------------------


def test_create_header_adds_file_in_diff_mode():
    workspace = _workspace()
    response = "<<<FILE CREATE pkg/util.py\ndef util():\n    return 1\n>>>FILE"
    child, err = apply_workspace_mutation(workspace, response, mutation_mode="diff")
    assert err is None
    assert child.files["pkg/util.py"] == "def util():\n    return 1\n"
    assert child.primary_file == "main.py"


def test_create_header_rejects_existing_and_casefold_targets_without_partial_apply():
    workspace = _workspace()
    response = (
        "<<<FILE CREATE new.py\nx = 1\n>>>FILE\n"
        "<<<FILE CREATE helper.py\ny = 2\n>>>FILE"
    )
    result, err = apply_workspace_mutation(workspace, response, mutation_mode="diff")
    assert (result, err) == (workspace, "helper.py:target_exists")
    result, err = apply_workspace_mutation(
        workspace, "<<<FILE CREATE Helper.PY\ny = 2\n>>>FILE", mutation_mode="diff"
    )
    assert (result, err) == (workspace, "Helper.PY:host_path_collision")


def test_create_header_conflicts_with_other_operations_on_same_path():
    workspace = _workspace()
    response = (
        "<<<FILE CREATE new.py\nx = 1\n>>>FILE\n"
        "<<<FILE MOVE helper.py -> new.py\n>>>FILE"
    )
    result, err = apply_workspace_mutation(workspace, response, mutation_mode="full")
    assert (result, err) == (workspace, "new.py:conflicting_file_operations")


def test_mutation_rejects_file_directory_collision():
    workspace = _workspace()
    response = "<<<FILE CREATE helper.py/inner.py\nx = 1\n>>>FILE"
    result, err = apply_workspace_mutation(workspace, response, mutation_mode="full")
    assert (result, err) == (workspace, "helper.py/inner.py:host_path_collision")


# --- materialization ------------------------------------------------------------


def test_materialize_rejects_collisions_before_writing_anything(tmp_path):
    root = tmp_path / "ws"
    workspace = CandidateWorkspace(
        files={"main.py": "x = 1\n", "pkg": "file\n", "pkg/mod.py": "y = 2\n"},
        primary_file="main.py",
    )
    with pytest.raises(CandidateMaterializationError) as excinfo:
        workspace.materialize(root)
    assert excinfo.value.reason == "candidate_path_collision"
    assert excinfo.value.paths == ("pkg", "pkg/mod.py")
    assert not root.exists()
    assert list(tmp_path.iterdir()) == []


def test_commit_materializes_new_topology(tmp_path):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    child, err = commit_workspace_topology(
        workspace,
        [
            WorkspaceTopologyOp.rename("helper.py", "lib/helper.py"),
            WorkspaceTopologyOp.create("lib/__init__.py", ""),
            WorkspaceTopologyOp.primary("lib/helper.py"),
        ],
        root,
    )
    assert err is None
    assert child.primary_file == "lib/helper.py"
    assert verify_materialized_workspace(child, root) is None
    assert sorted(_tree_bytes(root)) == ["lib/__init__.py", "lib/helper.py", "main.py"]
    assert _siblings(root) == []


def test_commit_into_fresh_root(tmp_path):
    root = tmp_path / "fresh"
    child, err = commit_workspace_topology(
        _workspace(), [WorkspaceTopologyOp.create("extra.py", "e = 1\n")], root
    )
    assert err is None
    assert verify_materialized_workspace(child, root) is None


def test_commit_rejected_transaction_leaves_root_untouched(tmp_path):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    before = _tree_bytes(root)
    result, err = commit_workspace_topology(
        workspace,
        [WorkspaceTopologyOp.create("new.py", ""), WorkspaceTopologyOp.create("NEW.py", "")],
        root,
    )
    assert err == "NEW.py:host_path_collision"
    assert result is workspace
    assert _tree_bytes(root) == before
    assert _siblings(root) == []


def test_commit_refuses_stale_root(tmp_path):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    (root / "helper.py").write_bytes(b"VALUE = 99\n")
    before = _tree_bytes(root)
    result, err = commit_workspace_topology(
        workspace, [WorkspaceTopologyOp.delete("helper.py")], root
    )
    assert err == "stale_root:helper.py:materialized_tree_mismatch:modified"
    assert result is workspace
    assert _tree_bytes(root) == before


def test_commit_write_failure_rolls_back_with_zero_partial_materialization(
    tmp_path, monkeypatch
):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    before = _tree_bytes(root)
    real_write_bytes = Path.write_bytes
    calls = {"n": 0}

    def flaky_write_bytes(self: Path, data: bytes) -> int:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", flaky_write_bytes)
    with pytest.raises(CandidateMaterializationError) as excinfo:
        commit_workspace_topology(
            workspace,
            [
                WorkspaceTopologyOp.create("a.py", "a = 1\n"),
                WorkspaceTopologyOp.create("b.py", "b = 1\n"),
                WorkspaceTopologyOp.delete("helper.py"),
            ],
            root,
        )
    monkeypatch.undo()
    assert excinfo.value.reason == "candidate_file_write_failed"
    assert _tree_bytes(root) == before
    assert _siblings(root) == []


def test_commit_swap_failure_restores_previous_root(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    before = _tree_bytes(root)
    real_rename = Path.rename

    def failing_rename(self: Path, target):
        if ".ws.tmp-" in self.name:
            raise OSError("rename refused")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)
    with pytest.raises(CandidateMaterializationError) as excinfo:
        commit_workspace_topology(
            workspace, [WorkspaceTopologyOp.rename("helper.py", "renamed.py")], root
        )
    monkeypatch.undo()
    assert excinfo.value.reason == "materialization_swap_failed"
    assert _tree_bytes(root) == before
    assert _siblings(root) == []


def test_commit_verification_mismatch_is_never_swapped_in(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    workspace = _workspace()
    workspace.materialize(root)
    before = _tree_bytes(root)
    real_verify = candidate_module.verify_materialized_workspace

    def corrupt_staging(candidate_workspace, staged_root):
        if Path(staged_root).name.startswith(".ws.tmp-"):
            (Path(staged_root) / "new.py").write_bytes(b"tampered\n")
        return real_verify(candidate_workspace, staged_root)

    monkeypatch.setattr(candidate_module, "verify_materialized_workspace", corrupt_staging)
    with pytest.raises(CandidateMaterializationError) as excinfo:
        commit_workspace_topology(workspace, [WorkspaceTopologyOp.create("new.py", "n\n")], root)
    monkeypatch.undo()
    assert excinfo.value.reason == "materialized_tree_mismatch"
    assert excinfo.value.paths == ("new.py",)
    assert _tree_bytes(root) == before
    assert _siblings(root) == []
