"""Hundreds-line multi-file codebase scale and untouched-file invariants."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from libreevolve.core.candidate import (
    CandidateMaterializationError,
    CandidateWorkspace,
    apply_workspace_mutation,
    materialized_tree_digests,
    normalize_editable_paths,
    tree_sha256_from_digests,
    untouched_file_violation,
    validate_untouched_files,
    verify_materialized_workspace,
    workspace_file_digests,
    workspace_tree_sha256,
)
from libreevolve.core.diff import skeleton_violation

EVOLVING_FILES = ("solver/heuristics.py", "solver/packing.py")
FROZEN_TEXT_FILES = (
    "main.py",
    "solver/__init__.py",
    "solver/io.py",
    "solver/geometry.py",
    "solver/scoring.py",
    "tools/report.py",
    "data/README.md",
    "data/instances.csv",
)
STATIC_PATH = "data/fixture.bin"
STATIC_BYTES = bytes(range(256)) * 4


def _frozen_module(name: str, functions: int) -> str:
    lines = [f'"""Generated frozen module {name}."""', "from __future__ import annotations", ""]
    for index in range(functions):
        lines += [
            "",
            f"def {name}_helper_{index}(values):",
            f'    """Helper {index} of {name}."""',
            "    total = 0",
            "    for value in values:",
            f"        total += value * {index + 1}",
            "    return total",
        ]
    return "\n".join(lines) + "\n"


def _evolving_module(name: str, blocks: int, body_lines: int) -> str:
    lines = [f'"""Generated evolving module {name}."""', "import math", ""]
    for block in range(blocks):
        lines += [f"FIXED_{block} = {block}", "", f"# EVOLVE-BLOCK-START {name}_{block}"]
        lines.append(f"def {name}_policy_{block}(x):")
        for step in range(body_lines):
            lines.append(f"    x = x + {step}  # step {step}")
        lines += ["    return x", "# EVOLVE-BLOCK-END", ""]
    lines += ["", "def fixed_tail():", "    return math.pi"]
    return "\n".join(lines) + "\n"


def _csv(rows: int) -> str:
    # CRLF line endings must survive materialization byte for byte.
    out = ["id,width,height,weight"]
    out += [f"{row},{row % 17 + 1},{row % 13 + 2},{(row * 7) % 101}" for row in range(rows)]
    return "\r\n".join(out) + "\r\n"


def make_codebase() -> CandidateWorkspace:
    files: dict[str, str | bytes] = {
        "main.py": _frozen_module("main", 8),
        "solver/__init__.py": '"""Solver package."""\n',
        "solver/io.py": _frozen_module("io", 10),
        "solver/geometry.py": _frozen_module("geometry", 12),
        "solver/scoring.py": _frozen_module("scoring", 9),
        "tools/report.py": _frozen_module("report", 6),
        "data/README.md": "# Data\n\n" + "".join(f"- note {i}: café ✓\n" for i in range(30)),
        "data/instances.csv": _csv(80),
        "solver/heuristics.py": _evolving_module("heur", 3, 12),
        "solver/packing.py": _evolving_module("pack", 2, 20),
        STATIC_PATH: STATIC_BYTES,
    }
    return CandidateWorkspace(files=files, primary_file="main.py")


def _line_count(workspace: CandidateWorkspace) -> int:
    return sum(len(text.splitlines()) for text in workspace.files.values())


def _read_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _independent_tree_sha256(root: Path) -> str:
    pairs = [
        [rel, hashlib.sha256(raw).hexdigest()] for rel, raw in sorted(_read_tree(root).items())
    ]
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode("utf-8")).hexdigest()


def _diff(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE\n"


def _file_section(path: str, body: str) -> str:
    return f"<<<FILE {path}\n{body}>>>FILE\n"


EDITABLE = frozenset(EVOLVING_FILES)


def test_generated_fixture_is_hundreds_of_lines_across_many_files():
    workspace = make_codebase()
    assert _line_count(workspace) >= 500
    assert len(workspace.files) == len(EVOLVING_FILES) + len(FROZEN_TEXT_FILES)
    assert all(len(workspace.files[path].splitlines()) >= 60 for path in EVOLVING_FILES)
    assert [item["path"] for item in workspace.static_files] == [STATIC_PATH]


def test_materialization_preserves_every_byte_and_exact_tree_sha256(tmp_path):
    workspace = make_codebase()
    workspace.materialize(tmp_path / "ws")
    tree = _read_tree(tmp_path / "ws")

    assert set(tree) == set(workspace.files) | {STATIC_PATH}
    for rel, text in workspace.files.items():
        assert tree[rel] == text.encode("utf-8")
    assert tree[STATIC_PATH] == STATIC_BYTES
    assert b"\r\n" in tree["data/instances.csv"]

    expected = workspace_file_digests(workspace)
    assert materialized_tree_digests(tmp_path / "ws") == expected
    assert list(expected) == sorted(expected)
    assert workspace_tree_sha256(workspace) == _independent_tree_sha256(tmp_path / "ws")
    assert verify_materialized_workspace(workspace, tmp_path / "ws") is None


def test_tree_sha256_is_order_independent_and_content_sensitive():
    workspace = make_codebase()
    digests = workspace_file_digests(workspace)
    reversed_digests = dict(reversed(list(digests.items())))
    assert tree_sha256_from_digests(reversed_digests) == workspace_tree_sha256(workspace)

    files = dict(workspace.files)
    files["data/instances.csv"] = files["data/instances.csv"].replace("\r\n", "\n")
    lf_only = CandidateWorkspace(files=files, primary_file="main.py", static_files=workspace.static_files)
    assert workspace_tree_sha256(lf_only) != workspace_tree_sha256(workspace)

    with pytest.raises(ValueError):
        tree_sha256_from_digests({"a.py": "not-a-digest"})


def test_evolve_block_mutation_leaves_untouched_files_byte_identical(tmp_path):
    workspace = make_codebase()
    workspace.materialize(tmp_path / "before")
    mutation = _file_section(
        "solver/packing.py",
        _diff(
            "def pack_policy_1(x):\n    x = x + 0  # step 0",
            "def pack_policy_1(x):\n    x = x * 2  # evolved step 0",
        ),
    )

    child, error = apply_workspace_mutation(workspace, mutation, editable_paths=EDITABLE)

    assert error is None
    child.materialize(tmp_path / "after")
    before = _read_tree(tmp_path / "before")
    after = _read_tree(tmp_path / "after")
    changed = sorted(rel for rel in before if before[rel] != after.get(rel))
    assert changed == ["solver/packing.py"]
    assert set(before) == set(after)
    assert b"evolved step 0" in after["solver/packing.py"]

    before_digests = workspace_file_digests(workspace)
    after_digests = workspace_file_digests(child)
    for rel in set(before_digests) - {"solver/packing.py"}:
        assert before_digests[rel] == after_digests[rel]
    assert workspace_tree_sha256(child) == _independent_tree_sha256(tmp_path / "after")
    assert validate_untouched_files(workspace, child, EDITABLE) is None


def test_multi_file_mutation_of_editable_regions_is_accepted():
    workspace = make_codebase()
    mutation = _file_section(
        "solver/heuristics.py", _diff("def heur_policy_2(x):\n    x = x + 0  # step 0", "def heur_policy_2(x):\n    x = x - 3")
    ) + _file_section("solver/packing.py", _diff("def pack_policy_0(x):\n    x = x + 0  # step 0", "def pack_policy_0(x):\n    x = 0"))

    child, error = apply_workspace_mutation(workspace, mutation, editable_paths=EDITABLE)

    assert error is None
    assert workspace_file_digests(child).keys() == workspace_file_digests(workspace).keys()
    for rel in FROZEN_TEXT_FILES:
        assert child.files[rel] == workspace.files[rel]


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (
            _file_section("solver/geometry.py", _diff("        total += value * 3", "        total -= 3")),
            "solver/geometry.py:" + untouched_file_violation("modified"),
        ),
        (
            "<<<FILE DELETE tools/report.py\n>>>FILE\n",
            "tools/report.py:" + untouched_file_violation("deleted"),
        ),
        (
            "<<<FILE MOVE solver/io.py -> solver/io2.py\n>>>FILE\n",
            "solver/io.py:" + untouched_file_violation("deleted"),
        ),
        (
            "<<<FILE solver/new_helper.py\nVALUE = 1\n>>>FILE\n",
            "solver/new_helper.py:" + untouched_file_violation("added"),
        ),
        (
            "<<<FILE STATIC "
            + STATIC_PATH
            + "\n"
            + base64.b64encode(b"tampered").decode("ascii")
            + "\n>>>FILE\n",
            STATIC_PATH + ":" + untouched_file_violation("modified"),
        ),
    ],
    ids=["modify", "delete", "move", "add", "static"],
)
def test_untouched_file_violations_are_rejected_deterministically(mutation, expected):
    workspace = make_codebase()
    digests = workspace_file_digests(workspace)
    if "STATIC" in mutation:
        # An llm_editable static member is the only way the static path can change.
        workspace.static_files = tuple(
            {**item, "mutation_policy": "llm_editable"} for item in workspace.static_files
        )
    full_mode = "<<<FILE solver/new_helper.py" in mutation
    mode = "full" if full_mode else "diff"

    results = [
        apply_workspace_mutation(workspace, mutation, mode, editable_paths=EDITABLE)
        for _ in range(3)
    ]

    for child, error in results:
        assert error == expected
        assert child is workspace
    assert workspace_file_digests(workspace) == digests


def test_same_mutations_pass_without_editable_restriction():
    workspace = make_codebase()
    mutation = _file_section(
        "solver/geometry.py", _diff("        total += value * 3", "        total -= 3")
    )
    child, error = apply_workspace_mutation(workspace, mutation)
    assert error is None
    assert validate_untouched_files(workspace, child, EDITABLE) == (
        "solver/geometry.py:" + untouched_file_violation("modified")
    )


def test_first_violation_in_sorted_path_order_is_reported():
    workspace = make_codebase()
    files = dict(workspace.files)
    files["tools/report.py"] += "# tampered\n"
    files["data/README.md"] += "tampered\n"
    files["solver/io.py"] += "# tampered\n"
    tampered = CandidateWorkspace(files=files, primary_file="main.py", static_files=workspace.static_files)

    assert validate_untouched_files(workspace, tampered, EDITABLE) == (
        "data/README.md:" + untouched_file_violation("modified")
    )
    assert validate_untouched_files(workspace, tampered, sorted(EDITABLE, reverse=True)) == (
        "data/README.md:" + untouched_file_violation("modified")
    )


def test_skeleton_violation_in_large_editable_file_is_rejected_deterministically():
    workspace = make_codebase()
    mutation = _file_section("solver/heuristics.py", _diff("FIXED_1 = 1", "FIXED_1 = 99"))
    outcomes = {
        apply_workspace_mutation(workspace, mutation, editable_paths=EDITABLE)[1] for _ in range(3)
    }
    assert len(outcomes) == 1
    (error,) = outcomes
    assert error.startswith("solver/heuristics.py:")
    assert "skeleton_violation" in error


def test_direct_skeleton_and_editable_delete_checks():
    workspace = make_codebase()
    files = dict(workspace.files)
    files["solver/packing.py"] = files["solver/packing.py"].replace("FIXED_0 = 0", "FIXED_0 = 5")
    altered = CandidateWorkspace(files=files, primary_file="main.py", static_files=workspace.static_files)
    assert validate_untouched_files(workspace, altered, EDITABLE) == (
        "solver/packing.py:" + skeleton_violation("fixed_text_changed")
    )

    files = dict(workspace.files)
    del files["solver/packing.py"]
    removed = CandidateWorkspace(files=files, primary_file="main.py", static_files=workspace.static_files)
    assert validate_untouched_files(workspace, removed, EDITABLE) == (
        "solver/packing.py:" + skeleton_violation("fixed_skeleton_file_deleted")
    )


def test_editable_file_without_regions_may_change_freely():
    workspace = make_codebase()
    files = dict(workspace.files)
    files["tools/report.py"] = "REWRITTEN = True\n"
    rewritten = CandidateWorkspace(files=files, primary_file="main.py", static_files=workspace.static_files)
    assert validate_untouched_files(workspace, rewritten, {"tools/report.py", *EDITABLE}) is None


def test_verify_materialized_workspace_detects_tampering(tmp_path):
    workspace = make_codebase()
    root = tmp_path / "ws"
    workspace.materialize(root)

    (root / "solver" / "scoring.py").write_bytes(
        workspace.files["solver/scoring.py"].replace("\n", "\r\n").encode("utf-8")
    )
    assert verify_materialized_workspace(workspace, root) == (
        "solver/scoring.py:materialized_tree_mismatch:modified"
    )

    workspace.materialize(root)
    (root / "extra.txt").write_bytes(b"x")
    assert verify_materialized_workspace(workspace, root) == (
        "extra.txt:materialized_tree_mismatch:unexpected"
    )

    workspace.materialize(root)
    (root / STATIC_PATH).unlink()
    assert verify_materialized_workspace(workspace, root) == (
        f"{STATIC_PATH}:materialized_tree_mismatch:missing"
    )


def test_materialized_tree_digests_rejects_links(tmp_path):
    workspace = make_codebase()
    root = tmp_path / "ws"
    workspace.materialize(root)
    try:
        os.symlink(root / "main.py", root / "alias.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")
    with pytest.raises(CandidateMaterializationError) as excinfo:
        materialized_tree_digests(root)
    assert excinfo.value.reason == "materialized_tree_link"
    assert excinfo.value.paths == ("alias.py",)


def test_materialized_tree_digests_requires_directory(tmp_path):
    with pytest.raises(CandidateMaterializationError) as excinfo:
        materialized_tree_digests(tmp_path / "missing")
    assert excinfo.value.reason == "materialized_tree_missing"


def test_editable_paths_are_normalized_and_validated():
    assert normalize_editable_paths(["solver\\packing.py", "main.py"]) == frozenset(
        {"solver/packing.py", "main.py"}
    )
    with pytest.raises(ValueError):
        normalize_editable_paths("main.py")
    with pytest.raises(ValueError):
        normalize_editable_paths([1])
    with pytest.raises(ValueError):
        normalize_editable_paths(["../escape.py"])
    with pytest.raises(ValueError):
        apply_workspace_mutation(make_codebase(), "x", editable_paths=[None])
