"""Seeded adversarial and fuzz tests for multi-file workspace mutations (#389).

Every generator below draws from :class:`random.Random` with a fixed seed and
a fixed case count, so each run explores exactly the same inputs and a failure
reproduces from its case index alone. No test touches the network or any path
outside ``tmp_path``. Set ``LIBREEVOLVE_TOPOLOGY_FUZZ_CASES`` to raise the case
count for a longer local soak; CI uses the bounded default.

Invariants checked:

* An invalid topology transaction, text-protocol mutation or commit returns
  the parent object, leaves its file map and primary byte-identical, and never
  touches the materialized parent tree.
* A valid transaction produces exactly the state an independent reference
  model predicts, with no portable path collision, and survives dict and disk
  round trips byte for byte.
* Untouched-file and EVOLVE-BLOCK skeleton checks hold for random edits,
  including the opt-in fuzzy SEARCH fallback.
"""

from __future__ import annotations

import os
import random
import sys
import unicodedata
from pathlib import Path

import pytest

from libreevolve.core import candidate as candidate_module
from libreevolve.core.candidate import (
    CandidateMaterializationError,
    CandidateWorkspace,
    WorkspaceTopologyOp,
    apply_candidate_mutation,
    apply_workspace_mutation,
    apply_workspace_topology,
    candidate_path_collision_key,
    commit_workspace_topology,
    editable_evolve_spans,
    find_candidate_path_collision,
    has_evolve_blocks,
    materialized_tree_digests,
    normalize_candidate_path,
    validate_skeleton_preserved,
    validate_untouched_files,
    verify_materialized_workspace,
    workspace_file_digests,
)
from libreevolve.core.diff import FuzzyMatchPolicy, apply_diff_detailed

SEED = 389
CASES = max(1, int(os.environ.get("LIBREEVOLVE_TOPOLOGY_FUZZ_CASES", "150")))
DISK_CASES = max(1, CASES // 5)

# Deliberately overlapping spellings: case variants, NFC/NFD, a Cyrillic
# homoglyph and a German sharp s whose case fold is "ss".
SAFE_COMPONENTS = (
    "a.py",
    "A.py",
    "b.py",
    "src",
    "Src",
    "SRC",
    "pkg",
    "util.py",
    unicodedata.normalize("NFC", "caf\u00e9.py"),
    "\u0430.py",  # Cyrillic small a: a distinct, non-colliding homoglyph
    "stra\u00dfe.py",
    "strasse.py",
    "data",
    "Data",
)
BLOCKED = (
    "def keep():\n    return 0\n"
    "# EVOLVE-BLOCK-START solve\n"
    "x = 1\n"
    "# EVOLVE-BLOCK-END\n"
)

# Each entry must be rejected by normalize_candidate_path as a whole path or
# as a component, on every host.
ADVERSARIAL_PATHS = (
    "",
    "/abs.py",
    "../escape.py",
    "src/../../escape.py",
    "a\x00b.py",
    "nul\x00",
    "tab\there.py",
    "bell\x07.py",
    "esc\x1b.py",
    "del\x7f.py",
    "line\nbreak.py",
    "zero\u200bwidth.py",
    "joiner\u200d.py",
    "bidi\u202e.py",
    "bom\ufeff.py",
    "nbsp\u00a0.py",
    "ideographic\u3000space.py",
    "\uff41.py",  # fullwidth a: NFKC-folds to "a.py"
    "\ufb01le.py",  # ligature fi
    "\u212a.py",  # Kelvin sign: canonically decomposes to "K"
    "\u2126.py",  # Ohm sign: canonically decomposes to Greek omega
    "c:drive.py",
    "stream.py:hidden",
    "trailing.py ",
    "trailing.py.",
    " leading.py",
    "pipe|.py",
    "star*.py",
    "q?.py",
    "angle<.py",
    'quote".py',
    ".hidden.py",
    "__pycache__/m.pyc",
    "src/./a.py",
    "src//a.py",
    "x" * 256,
    "/".join(["d"] * 600),
)
WINDOWS_RESERVED_PATHS = (
    "CON",
    "con.py",
    "Con.txt",
    "PRN.py",
    "aux",
    "AUX.tar.gz",
    "NUL",
    "nul.py",
    "COM1",
    "com9.py",
    "LPT1",
    "lpt9.log",
    "src/CON/a.py",
    "pkg/aux.py",
    # Win32 ignores trailing spaces and dots in a device-name stem.
    "CON .py",
    "aux .txt",
    "nul..py",
    # Device names Windows also reserves: console aliases and the 0 ports.
    "CONIN$",
    "conout$.py",
    "COM0",
    "lpt0.txt",
)


def _rng(label: str, index: int) -> random.Random:
    return random.Random(f"{SEED}:{label}:{index}")


def _random_path(rng: random.Random) -> str:
    depth = rng.choice((1, 1, 1, 2, 2, 3))
    return "/".join(rng.choice(SAFE_COMPONENTS) for _ in range(depth))


def _random_content(rng: random.Random) -> str:
    choice = rng.random()
    if choice < 0.05:
        return ""
    if choice < 0.12:
        return "caf\u00e9 \U0001f600 = '\u2028'\r\n"
    return "".join(
        f"v{rng.randrange(1000)} = {rng.randrange(10**6)}\n"
        for _ in range(rng.randrange(1, 4))
    )


def _random_workspace(rng: random.Random) -> CandidateWorkspace:
    while True:
        files: dict[str, str] = {}
        for _ in range(rng.randrange(1, 6)):
            files[_random_path(rng)] = _random_content(rng)
        if rng.random() < 0.3:
            # Only Python files support EVOLVE-BLOCK comment markers.
            files[_random_path(rng) + "/solver.py"] = BLOCKED
        if find_candidate_path_collision(list(files)) is not None:
            continue
        primary = rng.choice(sorted(files))
        return CandidateWorkspace(files=files, primary_file=primary)


def _snapshot(workspace: CandidateWorkspace) -> tuple[dict[str, str], str, tuple]:
    return (
        dict(workspace.files),
        workspace.primary_file,
        tuple(dict(item) for item in workspace.static_files),
    )


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _siblings(root: Path) -> list[str]:
    return sorted(entry.name for entry in root.parent.iterdir() if entry.name != root.name)


# --- independent reference model --------------------------------------------


def _model_key(path: str) -> str:
    # Written independently of candidate_path_collision_key: canonical caseless
    # matching per Unicode, then NFC so composed/decomposed forms agree.
    return unicodedata.normalize(
        "NFC", unicodedata.normalize("NFD", unicodedata.normalize("NFD", path).casefold())
    )


def _model_collides(paths: list[str]) -> bool:
    files: dict[str, str] = {}
    directories: dict[str, str] = {}
    for path in paths:
        files.setdefault(_model_key(path), path)
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            key = _model_key(parent)
            if key in files:
                return True
            if directories.setdefault(key, parent) != parent:
                return True
    return len(files) != len(set(paths))


def _model_apply(
    workspace: CandidateWorkspace, ops: list[WorkspaceTopologyOp]
) -> tuple[dict[str, str], str] | None:
    files = dict(workspace.files)
    primary: str | None = workspace.primary_file
    explicit: list[str] = []
    for op in ops:
        if op.kind == "create":
            if op.path in files:
                return None
            files[op.path] = op.content or ""
        elif op.kind == "delete":
            if op.path not in files or has_evolve_blocks(files[op.path]) or len(files) == 1:
                return None
            del files[op.path]
            if primary == op.path:
                primary = None
        elif op.kind == "rename":
            assert op.target is not None
            if (
                op.path == op.target
                or op.path not in files
                or op.target in files
                or has_evolve_blocks(files[op.path])
            ):
                return None
            files[op.target] = files.pop(op.path)
            if primary == op.path:
                primary = op.target
        else:
            explicit.append(op.path)
    if len(explicit) > 1:
        return None
    if explicit:
        if explicit[0] not in files:
            return None
        primary = explicit[0]
    if primary is None:
        return None
    if files == workspace.files and primary == workspace.primary_file:
        return None
    if _model_collides(list(files)):
        return None
    return files, primary


def _random_ops(rng: random.Random, workspace: CandidateWorkspace) -> list[WorkspaceTopologyOp]:
    live = list(workspace.files)
    ops: list[WorkspaceTopologyOp] = []
    for _ in range(rng.randrange(1, 6)):
        existing = rng.choice(live) if live and rng.random() < 0.8 else _random_path(rng)
        kind = rng.choice(("create", "create", "delete", "rename", "rename", "primary"))
        if kind == "create":
            path = _random_path(rng) if rng.random() < 0.8 else existing
            ops.append(WorkspaceTopologyOp.create(path, _random_content(rng)))
            live.append(path)
        elif kind == "delete":
            ops.append(WorkspaceTopologyOp.delete(existing))
        elif kind == "rename":
            target = _random_path(rng)
            if rng.random() < 0.15:
                target = candidate_case_variant(existing, rng)
            ops.append(WorkspaceTopologyOp.rename(existing, target))
            live.append(target)
        else:
            ops.append(WorkspaceTopologyOp.primary(existing))
    return ops


def candidate_case_variant(path: str, rng: random.Random) -> str:
    variant = path.swapcase() if rng.random() < 0.5 else path.upper()
    try:
        return normalize_candidate_path(variant)
    except ValueError:
        return path


# --- path validation --------------------------------------------------------


@pytest.mark.parametrize("raw", ADVERSARIAL_PATHS, ids=repr)
def test_adversarial_paths_rejected_everywhere(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_candidate_path(raw)
    workspace = CandidateWorkspace(files={"main.py": "x = 1\n"})
    before = _snapshot(workspace)
    for ops in (
        [WorkspaceTopologyOp.create(raw, "y = 2\n")],
        [WorkspaceTopologyOp.rename("main.py", raw)],
        [WorkspaceTopologyOp.create("ok.py", "z\n"), WorkspaceTopologyOp.primary(raw)],
    ):
        child, error = apply_workspace_topology(workspace, ops)
        assert child is workspace
        assert error is not None
        assert _snapshot(workspace) == before
    if "\n" not in raw and raw.strip() == raw and raw:
        text = f"<<<FILE CREATE {raw}\ny = 2\n>>>FILE\n"
        child, error = apply_workspace_mutation(workspace, text, "full")
        assert child is workspace
        assert error is not None
        assert _snapshot(workspace) == before


@pytest.mark.parametrize("raw", WINDOWS_RESERVED_PATHS)
def test_windows_reserved_device_names_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_candidate_path(raw)
    workspace = CandidateWorkspace(files={"main.py": "x = 1\n"})
    child, error = apply_workspace_topology(
        workspace, [WorkspaceTopologyOp.rename("main.py", raw)]
    )
    assert child is workspace
    assert error is not None and error.endswith(":unsafe_path")


@pytest.mark.parametrize(
    "allowed",
    ("CONSOLE.py", "console", "auxiliary.py", "com10.py", "lpt.py", "nullable.py", "conin.py"),
)
def test_device_name_lookalikes_remain_allowed(allowed: str) -> None:
    assert normalize_candidate_path(allowed) == allowed


def test_random_control_and_format_characters_rejected() -> None:
    rng = random.Random(f"{SEED}:controls")
    bad_chars = [chr(code) for code in range(32)] + ["\x7f"]
    bad_chars += [chr(code) for code in range(0x80, 0xFFFF) if unicodedata.category(chr(code)) == "Cf"]
    for _ in range(CASES):
        char = rng.choice(bad_chars)
        stem = rng.choice(SAFE_COMPONENTS)
        position = rng.randrange(len(stem) + 1)
        raw = stem[:position] + char + stem[position:]
        with pytest.raises(ValueError):
            normalize_candidate_path(f"src/{raw}")


# --- topology transactions --------------------------------------------------


def test_random_topology_transactions_match_reference_model() -> None:
    successes = failures = 0
    for index in range(CASES * 4):
        rng = _rng("topology", index)
        workspace = _random_workspace(rng)
        before = _snapshot(workspace)
        ops = _random_ops(rng, workspace)
        expected = _model_apply(workspace, ops)
        child, error = apply_workspace_topology(workspace, ops)
        context = f"case={index} ops={ops!r} files={sorted(workspace.files)}"
        assert _snapshot(workspace) == before, context
        if expected is None:
            assert error is not None, context
            assert child is workspace, context
            failures += 1
            continue
        assert error is None, f"{context} error={error}"
        files, primary = expected
        assert child.files == files, context
        assert child.primary_file == primary, context
        assert child.static_files == workspace.static_files, context
        assert find_candidate_path_collision(list(child.files)) is None, context
        assert CandidateWorkspace.from_dict(child.to_dict()).to_dict() == child.to_dict()
        successes += 1
    # The generator must exercise both outcomes, or the suite proves nothing.
    assert successes >= CASES // 4
    assert failures >= CASES // 4


def test_case_and_unicode_collisions_always_rejected() -> None:
    pairs = [
        ("a.py", "A.py"),
        ("src/a.py", "Src/b.py"),
        ("stra\u00dfe.py", "strasse.py"),
        ("STRASSE.py", "stra\u00dfe.py"),
        ("data", "Data/x.py"),
        ("pkg/util.py", "PKG/util.py/x.py"),
        ("\u0130.py", "i\u0307.py"),  # dotted capital I folds to i + combining dot
        ("\u03a9.py", "\u03c9.py"),  # Greek capital/small omega
    ]
    for existing, colliding in pairs:
        try:
            colliding = normalize_candidate_path(colliding)
        except ValueError:
            continue
        workspace = CandidateWorkspace(files={existing: "1\n", "main.py": "m\n"}, primary_file="main.py")
        before = _snapshot(workspace)
        for ops in (
            [WorkspaceTopologyOp.create(colliding, "2\n")],
            [WorkspaceTopologyOp.rename("main.py", colliding)],
        ):
            child, error = apply_workspace_topology(workspace, ops)
            assert child is workspace, (existing, colliding)
            assert error is not None and error.endswith(":host_path_collision"), error
            assert _snapshot(workspace) == before
        text = f"<<<FILE CREATE {colliding}\n2\n>>>FILE\n"
        child, error = apply_workspace_mutation(workspace, text, "full")
        assert child is workspace
        assert error is not None and error.endswith(":host_path_collision"), error


def test_decomposed_paths_normalize_to_one_composed_spelling() -> None:
    nfc = unicodedata.normalize("NFC", "caf\u00e9.py")
    nfd = unicodedata.normalize("NFD", "caf\u00e9.py")
    assert normalize_candidate_path(nfd) == nfc
    workspace = CandidateWorkspace(files={nfc: "1\n", "main.py": "m\n"}, primary_file="main.py")
    child, error = apply_workspace_topology(workspace, [WorkspaceTopologyOp.create(nfd, "2\n")])
    assert child is workspace
    assert error == f"{nfc}:target_exists"


def test_cyrillic_homoglyph_is_a_distinct_path_not_a_collision() -> None:
    workspace = CandidateWorkspace(files={"a.py": "latin\n"}, primary_file="a.py")
    child, error = apply_workspace_topology(
        workspace, [WorkspaceTopologyOp.create("\u0430.py", "cyrillic\n")]
    )
    assert error is None
    assert child.files == {"a.py": "latin\n", "\u0430.py": "cyrillic\n"}
    assert candidate_path_collision_key("a.py") != candidate_path_collision_key("\u0430.py")


def test_case_only_rename_is_a_valid_transaction() -> None:
    workspace = CandidateWorkspace(files={"a.py": "1\n", "main.py": "m\n"}, primary_file="a.py")
    child, error = apply_workspace_topology(workspace, [WorkspaceTopologyOp.rename("a.py", "A.py")])
    assert error is None
    assert child.files == {"A.py": "1\n", "main.py": "m\n"}
    assert child.primary_file == "A.py"


# --- text protocol ----------------------------------------------------------


def _render_sections(rng: random.Random, workspace: CandidateWorkspace) -> tuple[str, set[str]]:
    """Render a random <<<FILE ...>>>FILE payload; return it with touched paths."""
    paths = list(workspace.files)
    used: set[str] = set()
    sections: list[str] = []
    touched: set[str] = set()
    for _ in range(rng.randrange(1, 5)):
        roll = rng.random()
        source = rng.choice(paths)
        if roll < 0.35 and source not in used:
            used.add(source)
            touched.add(source)
            sections.append(f"<<<FILE {source}\n{_random_content(rng)}>>>FILE\n")
        elif roll < 0.55:
            path = _random_path(rng)
            if path in used:
                continue
            used.add(path)
            touched.add(path)
            sections.append(f"<<<FILE CREATE {path}\n{_random_content(rng)}>>>FILE\n")
        elif roll < 0.7 and source not in used:
            used.add(source)
            touched.add(source)
            sections.append(f"<<<FILE DELETE {source}\n>>>FILE\n")
        elif roll < 0.9 and source not in used:
            target = _random_path(rng)
            if target in used:
                continue
            used.update({source, target})
            touched.update({source, target})
            sections.append(f"<<<FILE MOVE {source} -> {target}\n>>>FILE\n")
        elif roll >= 0.9:
            sections.append(f"<<<FILE PRIMARY {source}\n>>>FILE\n")
            touched.add(source)
    if rng.random() < 0.1:
        sections.append("<<<FILE ../escape.py\nboom\n>>>FILE\n")
    if rng.random() < 0.05:
        sections.append("<<<FILE dangling.py\nno end marker\n")
    return "".join(sections), touched


def test_random_file_section_mutations_are_all_or_nothing() -> None:
    successes = failures = 0
    for index in range(CASES * 2):
        rng = _rng("sections", index)
        workspace = _random_workspace(rng)
        before = _snapshot(workspace)
        before_digests = workspace_file_digests(workspace)
        text, touched = _render_sections(rng, workspace)
        context = f"case={index} text={text!r}"
        child, error = apply_workspace_mutation(workspace, text, "full")
        assert _snapshot(workspace) == before, context
        if error is not None:
            assert child is workspace, context
            failures += 1
            continue
        successes += 1
        assert find_candidate_path_collision(list(child.files)) is None, context
        after_digests = workspace_file_digests(child)
        for path, digest in before_digests.items():
            if path not in touched:
                assert after_digests.get(path) == digest, f"{context} path={path}"
        assert set(after_digests) - set(before_digests) <= touched, context
        assert validate_untouched_files(workspace, child, touched) is None, context
        # Every successful mutation is also accepted with an explicit allowlist.
        checked, checked_error = apply_workspace_mutation(
            workspace, text, "full", editable_paths=touched
        )
        assert checked_error is None, context
        assert checked.files == child.files and checked.primary_file == child.primary_file
        changed = sorted(
            path
            for path in set(before_digests) | set(after_digests)
            if before_digests.get(path) != after_digests.get(path)
        )
        if changed:
            narrowed = touched - {changed[0]}
            violation = validate_untouched_files(workspace, child, narrowed)
            assert violation is not None and violation.startswith(f"{changed[0]}:"), context
            rejected, rejected_error = apply_workspace_mutation(
                workspace, text, "full", editable_paths=narrowed
            )
            assert rejected is workspace and rejected_error == violation, context
    assert successes >= CASES // 4
    assert failures >= CASES // 10


# --- disk transactions ------------------------------------------------------


def test_random_commits_round_trip_or_leave_parent_tree_untouched(tmp_path: Path) -> None:
    committed = 0
    for index in range(DISK_CASES):
        rng = _rng("commit", index)
        workspace = _random_workspace(rng)
        root = tmp_path / f"case{index}" / "ws"
        workspace.materialize(root)
        tree_before = _tree_bytes(root)
        ops = _random_ops(rng, workspace)
        child, error = commit_workspace_topology(workspace, ops, root)
        context = f"case={index} ops={ops!r}"
        assert _siblings(root) == [], context
        if error is not None:
            assert child is workspace, context
            assert _tree_bytes(root) == tree_before, context
            continue
        committed += 1
        assert verify_materialized_workspace(child, root) is None, context
        assert materialized_tree_digests(root) == workspace_file_digests(child), context
        assert {
            path: data.decode("utf-8") for path, data in _tree_bytes(root).items()
        } == child.files, context
    assert committed >= 1


def test_commit_with_symlink_ancestor_injection_never_writes_outside(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    real = tmp_path / "real"
    workspace = CandidateWorkspace(files={"main.py": "m\n", "a.py": "1\n"})
    workspace.materialize(real / "ws")
    link = tmp_path / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")
    ops = [WorkspaceTopologyOp.create("b.py", "2\n")]
    with pytest.raises(CandidateMaterializationError) as excinfo:
        commit_workspace_topology(workspace, ops, link / "ws")
    assert excinfo.value.reason == "candidate_root_linked_ancestor"
    assert list(outside.iterdir()) == []


def test_commit_with_planted_inner_symlink_is_rejected_untouched(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("keep\n", encoding="utf-8")
    workspace = CandidateWorkspace(files={"main.py": "m\n", "src/a.py": "1\n"})
    root = tmp_path / "ws"
    workspace.materialize(root)
    planted = root / "src" / "escape"
    try:
        planted.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")
    ops = [WorkspaceTopologyOp.create("src/escape/new.py", "2\n")]
    try:
        child, error = commit_workspace_topology(workspace, ops, root)
    except CandidateMaterializationError as exc:
        assert exc.reason in {"candidate_root_contains_link", "materialized_tree_link"}
    else:
        assert child is workspace
        assert error is not None and error.startswith("stale_root:")
    assert planted.is_symlink()
    assert sorted(entry.name for entry in outside.iterdir()) == ["secret.txt"]
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "keep\n"
    assert (root / "src" / "a.py").read_bytes() == b"1\n"


def test_commit_rejects_root_that_is_itself_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    workspace = CandidateWorkspace(files={"main.py": "m\n"})
    workspace.materialize(real)
    link = tmp_path / "ws"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")
    before = _tree_bytes(real)
    try:
        child, error = commit_workspace_topology(
            workspace, [WorkspaceTopologyOp.create("b.py", "2\n")], link
        )
    except CandidateMaterializationError as exc:
        assert exc.reason in {"candidate_root_link", "materialized_tree_link"}
    else:
        assert child is workspace and error is not None
    assert link.is_symlink()
    assert _tree_bytes(real) == before


def test_partial_write_failure_rolls_back_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = CandidateWorkspace(files={"main.py": "m\n", "a.py": "1\n"})
    root = tmp_path / "ws"
    workspace.materialize(root)
    before = _tree_bytes(root)
    original_write = Path.write_bytes
    calls = {"count": 0}

    def flaky_write(self: Path, data: bytes) -> int:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        return original_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", flaky_write)
    ops = [WorkspaceTopologyOp.create("b.py", "2\n"), WorkspaceTopologyOp.rename("a.py", "c.py")]
    with pytest.raises(CandidateMaterializationError) as excinfo:
        commit_workspace_topology(workspace, ops, root)
    monkeypatch.undo()
    assert excinfo.value.reason == "candidate_file_write_failed"
    assert _tree_bytes(root) == before
    assert _siblings(root) == []


# --- EVOLVE-BLOCK and fuzzy SEARCH ------------------------------------------


def _random_blocked_file(rng: random.Random) -> tuple[str, list[str]]:
    lines: list[str] = ["def fixed_header():", "    return 'skeleton'"]
    interior_lines: list[str] = []
    for block in range(rng.randrange(1, 4)):
        indent = "    " * rng.randrange(0, 2)
        lines.append(f"{indent}# EVOLVE-BLOCK-START block_{block}")
        for line in range(rng.randrange(1, 5)):
            text = f"{indent}value_{block}_{line} = compute_{rng.randrange(10**6)}(alpha, beta)"
            lines.append(text)
            interior_lines.append(text)
        lines.append(f"{indent}# EVOLVE-BLOCK-END")
        lines.append(f"skeleton_{block} = {block}")
    return "\n".join(lines) + "\n", interior_lines


def _diff(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


def test_random_fuzzy_search_never_breaks_skeleton() -> None:
    policy = FuzzyMatchPolicy()
    applied = rejected = 0
    for index in range(CASES * 2):
        rng = _rng("fuzzy", index)
        code, interior = _random_blocked_file(rng)
        regions = editable_evolve_spans(code)
        skeleton_lines = [
            line for line in code.splitlines() if line not in interior and line.strip()
        ]
        roll = rng.random()
        if roll < 0.6:
            search = rng.choice(interior)
            # Drift the indentation and trailing whitespace the fuzzy path tolerates.
            if rng.random() < 0.5:
                search = "  " + search.lstrip() + "  "
            replace = search.strip() + f"  # mutated {index}"
        elif roll < 0.85:
            search = rng.choice(skeleton_lines)
            replace = "# hijacked skeleton"
        else:
            search = "\n".join(rng.sample(code.splitlines(), k=2))
            replace = "# straddle"
        application = apply_diff_detailed(
            code, _diff(search, replace), fuzzy=policy, editable_regions=regions
        )
        context = f"case={index} search={search!r}"
        if application.error is not None:
            assert application.code == code, context
            rejected += 1
            continue
        applied += 1
        assert validate_skeleton_preserved(code, application.code) is None, context
        workspace = CandidateWorkspace(files={"main.py": code, "helper.py": "h = 1\n"})
        child = CandidateWorkspace(
            files={"main.py": application.code, "helper.py": "h = 1\n"}
        )
        assert validate_untouched_files(workspace, child, {"main.py"}) is None, context
        assert validate_untouched_files(workspace, child, {"helper.py"}) == (
            "main.py:untouched_file_violation:modified"
        )
    assert applied >= CASES // 4
    assert rejected >= CASES // 4


def test_random_workspace_diff_sections_respect_evolve_blocks() -> None:
    for index in range(CASES):
        rng = _rng("workspace-diff", index)
        code, interior = _random_blocked_file(rng)
        workspace = CandidateWorkspace(
            files={"main.py": code, "pkg/helper.py": "h = 1\n"}, primary_file="main.py"
        )
        before = _snapshot(workspace)
        if rng.random() < 0.6:
            search = rng.choice(interior)
        else:
            search = rng.choice(["def fixed_header():", "    return 'skeleton'", "skeleton_0 = 0"])
        text = f"<<<FILE main.py\n{_diff(search, search + '  # m')}\n>>>FILE\n"
        if rng.random() < 0.3:
            text += "<<<FILE DELETE main.py\n>>>FILE\n"
        child, error = apply_workspace_mutation(
            workspace, text, "diff", editable_paths={"main.py"}
        )
        context = f"case={index} text={text!r}"
        assert _snapshot(workspace) == before, context
        if error is not None:
            assert child is workspace, context
            continue
        assert validate_skeleton_preserved(code, child.files["main.py"]) is None, context
        assert child.files["pkg/helper.py"] == "h = 1\n"


def test_evolve_block_files_cannot_be_deleted_or_moved_by_topology() -> None:
    workspace = CandidateWorkspace(files={"main.py": "m\n", "solver.py": BLOCKED})
    before = _snapshot(workspace)
    for ops in (
        [WorkspaceTopologyOp.delete("solver.py")],
        [WorkspaceTopologyOp.rename("solver.py", "Solver.py")],
        [WorkspaceTopologyOp.create("x.py", "1\n"), WorkspaceTopologyOp.delete("solver.py")],
    ):
        child, error = apply_workspace_topology(workspace, ops)
        assert child is workspace
        assert error is not None and "skeleton_violation" in error
        assert _snapshot(workspace) == before


# --- raw payload fuzzing ----------------------------------------------------

PAYLOAD_TOKENS = (
    "<<<FILE",
    ">>>FILE",
    "MOVE",
    "DELETE",
    "CREATE",
    "PRIMARY",
    "PATH",
    "STATIC",
    "BINARY",
    "->",
    "a.py",
    "A.py",
    "main.py",
    "src/x.py",
    " ",
    "\t",
    "\n",
    "\r\n",
    "x=1",
    "<<<<<<< SEARCH",
    "=======",
    ">>>>>>> REPLACE",
    "<<<BLOCK",
    ">>>BLOCK",
    "# EVOLVE-BLOCK-START b",
    "# EVOLVE-BLOCK-END",
    "```",
    "\u00df",
    "\u0130",
    "QUJD",
    "..",
    "/",
    "\\",
    "CON",
    "\x00",
)
BLOCKED_MAIN = "x=1\n# EVOLVE-BLOCK-START b\ny=2\n# EVOLVE-BLOCK-END\n"


def test_random_raw_payloads_never_raise_and_never_mutate_parent() -> None:
    workspace = CandidateWorkspace(
        files={"main.py": BLOCKED_MAIN, "a.py": "a\n"}, primary_file="main.py"
    )
    before = _snapshot(workspace)
    for index in range(CASES * 10):
        rng = _rng("payload", index)
        text = "".join(rng.choice(PAYLOAD_TOKENS) for _ in range(rng.randrange(1, 30)))
        editable = None if rng.random() < 0.5 else {"main.py"}
        for mode in ("diff", "full"):
            child, error = apply_workspace_mutation(
                workspace, text, mode, editable_paths=editable
            )
            assert _snapshot(workspace) == before, f"case={index} text={text!r}"
            if error is not None:
                assert child is workspace, f"case={index} text={text!r}"
            else:
                assert validate_skeleton_preserved(BLOCKED_MAIN, child.files["main.py"]) is None


@pytest.mark.parametrize(
    "interior",
    (
        "x\n\t`\n\x00\n",
        "\t```..\n\x00CREATE\x00```\\=======MOVESTATIC\\\n",
    ),
)
def test_tokenizer_system_error_in_evolve_block_is_a_rejection(interior: str) -> None:
    # Regression: CPython 3.12's C tokenizer raised SystemError for an
    # unexpected indent followed by a NUL byte, escaping
    # apply_workspace_mutation. Python 3.11's pure-Python tokenizer scans past
    # the NUL instead, so there the edit may apply cleanly. On every version no
    # exception escapes, the parent is never mutated, and a success keeps the
    # skeleton.
    workspace = CandidateWorkspace(files={"main.py": BLOCKED_MAIN})
    before = _snapshot(workspace)
    child, error = apply_workspace_mutation(
        workspace, f"<<<FILE main.py\n{interior}>>>FILE\n", "full"
    )
    assert _snapshot(workspace) == before
    code, code_error = apply_candidate_mutation(BLOCKED_MAIN, interior, "full")
    if sys.version_info >= (3, 12):
        assert child is workspace
        assert error == "main.py:skeleton_violation:evolve_markers_broken"
        assert code == BLOCKED_MAIN
        assert code_error == "skeleton_violation:evolve_markers_broken"
        return
    if error is not None:
        assert child is workspace
        assert error.startswith("main.py:")
    else:
        assert validate_skeleton_preserved(BLOCKED_MAIN, child.files["main.py"]) is None
    if code_error is not None:
        assert code == BLOCKED_MAIN
    else:
        assert validate_skeleton_preserved(BLOCKED_MAIN, code) is None


def test_tokenizer_system_error_is_a_rejection_on_every_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Version-independent regression for the runtime fix: whatever internal
    # error the tokenizer raises is a typed rejection, never an escape.
    def broken_tokenizer(readline: object) -> object:
        raise SystemError("returned a result with an exception set")
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(candidate_module.tokenize, "generate_tokens", broken_tokenizer)
    workspace = CandidateWorkspace(files={"main.py": BLOCKED_MAIN})
    before = _snapshot(workspace)
    child, error = apply_workspace_mutation(
        workspace, "<<<FILE main.py\ny=3\n>>>FILE\n", "full"
    )
    assert _snapshot(workspace) == before
    if error is not None:
        assert child is workspace
    else:
        assert validate_skeleton_preserved(BLOCKED_MAIN, child.files["main.py"]) is None
