"""Offline checks for the explicitly mediated artifact boundary."""

from itertools import product

import pytest

from libreevolve.core.external_command_policy import (
    ArtifactAccessDenied,
    ArtifactKind,
    ArtifactOperation,
    ArtifactRole,
    dispatch_artifact_operation,
)


ALLOWED = {
    ArtifactRole.CANDIDATE: {
        (ArtifactKind.EDITABLE, ArtifactOperation.READ),
        (ArtifactKind.EDITABLE, ArtifactOperation.WRITE),
    },
    ArtifactRole.VERIFIER: {
        (ArtifactKind.EDITABLE, ArtifactOperation.READ),
        (ArtifactKind.VERIFIER_INPUT, ArtifactOperation.READ),
        (ArtifactKind.BUDGET, ArtifactOperation.READ),
        (ArtifactKind.SEALED_EVIDENCE, ArtifactOperation.READ),
    },
    ArtifactRole.CONTROLLER: {
        (kind, operation)
        for kind, operation in product(ArtifactKind, ArtifactOperation)
        if (kind, operation) != (ArtifactKind.SEALED_EVIDENCE, ArtifactOperation.WRITE)
    },
}


@pytest.mark.parametrize(
    "role,kind,operation", list(product(ArtifactRole, ArtifactKind, ArtifactOperation))
)
def test_matrix(tmp_path, role, kind, operation):
    calls = []
    def callback():
        calls.append("called")
        return 42

    args = (role, kind, operation, tmp_path / "artifact", tmp_path, callback)
    if (kind, operation) in ALLOWED[role]:
        assert dispatch_artifact_operation(*args) == 42
        assert calls == ["called"]
    else:
        with pytest.raises(ArtifactAccessDenied):
            dispatch_artifact_operation(*args)
        assert calls == []


@pytest.mark.parametrize("alias", ["direct", "dotdot", "symlink"])
@pytest.mark.parametrize("operation", list(ArtifactOperation))
def test_candidate_held_out_aliases_denied(tmp_path, alias, operation):
    held = tmp_path / "held_out"
    held.mkdir()
    (held / "secret").write_text("protected content")
    link = tmp_path / "link"
    if alias == "symlink":
        link.symlink_to(held, target_is_directory=True)
    path = {"direct": held / "secret", "dotdot": tmp_path / "other" / ".." / "held_out" / "secret", "symlink": link / "secret"}[alias]
    calls = []
    with pytest.raises(ArtifactAccessDenied) as error:
        dispatch_artifact_operation(ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, operation, path, tmp_path, lambda: calls.append(1))
    assert not calls
    assert "secret" not in str(error.value)
    assert str(tmp_path) not in str(error.value)
    assert "protected content" not in str(error.value)


@pytest.mark.parametrize("index,value", [(0, "candidate"), (1, "editable"), (2, "read"), (0, None), (1, None), (2, None)])
def test_unknown_values_fail_closed(tmp_path, index, value):
    args = [ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.READ]
    args[index] = value
    calls = []
    with pytest.raises(ArtifactAccessDenied):
        dispatch_artifact_operation(*args, tmp_path / "artifact", tmp_path, lambda: calls.append(1))
    assert not calls


def test_callback_failure_propagates(tmp_path):
    def callback():
        raise RuntimeError("operation failed")
    with pytest.raises(RuntimeError, match="operation failed"):
        dispatch_artifact_operation(ArtifactRole.CONTROLLER, ArtifactKind.BUDGET, ArtifactOperation.WRITE, tmp_path / "budget", tmp_path, callback)


def test_unresolvable_path_denied_without_callback(tmp_path):
    calls = []
    with pytest.raises(ArtifactAccessDenied) as error:
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.READ,
            "protected\x00content", tmp_path, lambda: calls.append(1),
        )
    assert not calls
    assert "protected" not in str(error.value)


@pytest.mark.parametrize("aliased_problem", [False, True])
@pytest.mark.parametrize("held_out", [False, True])
@pytest.mark.parametrize("operation", list(ArtifactOperation))
def test_candidate_combined_symlink_and_parent_components(
    tmp_path, aliased_problem, held_out, operation
):
    container = tmp_path / "container"
    problem = container / "problem"
    public_dir = problem / "work" / "held_out"
    public_dir.mkdir(parents=True)
    (problem / "work" / "subdir").mkdir()
    protected_dir = problem / "held_out"
    (protected_dir / "subdir").mkdir(parents=True)
    (public_dir / "report").write_text("public")
    (protected_dir / "report").write_text("protected")
    (container / "subdir").mkdir()
    problem_link = tmp_path / "problem_link"
    path_link = problem / "link"
    try:
        problem_link.symlink_to(container / "subdir", target_is_directory=True)
        path_link.symlink_to(
            protected_dir / "subdir" if held_out else problem / "work" / "subdir",
            target_is_directory=True,
        )
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    problem_arg = problem_link / ".." / "problem" if aliased_problem else problem
    path = path_link / ".." / ("report" if held_out else "held_out/report")
    assert path.read_text() == ("protected" if held_out else "public")
    calls = []
    args = (ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, operation, path, problem_arg,
            lambda: calls.append(1))
    if held_out:
        with pytest.raises(ArtifactAccessDenied):
            dispatch_artifact_operation(*args)
        assert not calls
    else:
        dispatch_artifact_operation(*args)
        assert calls == [1]


def test_candidate_denied_when_problem_root_has_symlink_and_parent(tmp_path):
    container = tmp_path / "container"
    held = container / "problem" / "held_out"
    held.mkdir(parents=True)
    (held / "report").write_text("protected")
    (container / "subdir").mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(container / "subdir", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    calls = []
    with pytest.raises(ArtifactAccessDenied):
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.READ,
            held / "report", link / ".." / "problem", lambda: calls.append(1),
        )
    assert not calls
