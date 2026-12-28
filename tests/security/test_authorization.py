"""Offline checks for the explicitly mediated artifact boundary."""

from itertools import product
import os
from pathlib import Path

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


@pytest.fixture
def make_symlink():
    def create(link, target):
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
    return create


def test_symlink_fixture_skips_when_unavailable(make_symlink, tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("symlink privilege unavailable")

    monkeypatch.setattr(Path, "symlink_to", unavailable)
    with pytest.raises(pytest.skip.Exception, match="symlinks unavailable"):
        make_symlink(tmp_path / "link", tmp_path)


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
def test_candidate_held_out_aliases_denied(tmp_path, alias, operation, make_symlink):
    held = tmp_path / "held_out"
    held.mkdir()
    (held / "secret").write_text("protected content")
    link = tmp_path / "link"
    if alias == "symlink":
        make_symlink(link, held)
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


@pytest.fixture(params=["native", "compatibility"])
def candidate_resolution(request, monkeypatch):
    if request.param == "compatibility":
        monkeypatch.setattr("libreevolve.core.evidence_partition._ALLOW_MISSING", None)


@pytest.mark.parametrize("operation", list(ArtifactOperation))
@pytest.mark.parametrize("loop_name", ["workspace", "held_out"])
def test_candidate_symlink_loop_denied_before_callback(
    tmp_path, make_symlink, operation, loop_name, candidate_resolution
):
    loop = tmp_path / loop_name
    make_symlink(loop, loop)
    calls = []
    with pytest.raises(ArtifactAccessDenied, match="^artifact operation denied$"):
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, operation,
            tmp_path / "workspace" / "artifact", tmp_path, lambda: calls.append(1),
        )
    assert not calls


def test_candidate_can_create_missing_public_path(tmp_path, candidate_resolution):
    artifact = tmp_path / "workspace" / "new" / "artifact"

    def write():
        artifact.parent.mkdir(parents=True)
        artifact.write_text("public")

    dispatch_artifact_operation(
        ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.WRITE,
        artifact, tmp_path, write,
    )
    assert artifact.read_text() == "public"


def test_candidate_cannot_create_through_dangling_held_out_alias(
    tmp_path, make_symlink, candidate_resolution
):
    alias = tmp_path / "alias"
    make_symlink(alias, tmp_path / "held_out" / "new")
    calls = []
    with pytest.raises(ArtifactAccessDenied):
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.WRITE,
            alias / "artifact", tmp_path, lambda: calls.append(1),
        )
    assert not calls


def test_unresolvable_path_denied_without_callback(tmp_path, monkeypatch):
    artifact = tmp_path / "protected"
    realpath = os.path.realpath

    def resolve(path, *args, **kwargs):
        if Path(path) == artifact:
            raise OSError("cannot resolve protected artifact")
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve)
    calls = []
    with pytest.raises(ArtifactAccessDenied) as error:
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.READ,
            artifact, tmp_path, lambda: calls.append(1),
        )
    assert not calls
    assert "protected" not in str(error.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX resolves symlinks before parent components")
@pytest.mark.parametrize("aliased_problem", [False, True])
@pytest.mark.parametrize("held_out", [False, True])
@pytest.mark.parametrize("operation", list(ArtifactOperation))
def test_candidate_combined_symlink_and_parent_components(
    tmp_path, aliased_problem, held_out, operation, make_symlink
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
    make_symlink(problem_link, container / "subdir")
    make_symlink(
        path_link, protected_dir / "subdir" if held_out else problem / "work" / "subdir"
    )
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX resolves symlinks before parent components")
def test_candidate_denied_when_problem_root_has_symlink_and_parent(tmp_path, make_symlink):
    container = tmp_path / "container"
    held = container / "problem" / "held_out"
    held.mkdir(parents=True)
    (held / "report").write_text("protected")
    (container / "subdir").mkdir()
    link = tmp_path / "link"
    make_symlink(link, container / "subdir")
    calls = []
    with pytest.raises(ArtifactAccessDenied):
        dispatch_artifact_operation(
            ArtifactRole.CANDIDATE, ArtifactKind.EDITABLE, ArtifactOperation.READ,
            held / "report", link / ".." / "problem", lambda: calls.append(1),
        )
    assert not calls


@pytest.mark.skipif(os.name != "nt", reason="Windows normalizes parent components before symlinks")
@pytest.mark.parametrize("aliased_problem", [False, True])
@pytest.mark.parametrize("held_out", [False, True])
@pytest.mark.parametrize("operation", list(ArtifactOperation))
def test_windows_combined_symlink_and_parent_components(
    tmp_path, aliased_problem, held_out, operation, make_symlink
):
    problem = tmp_path / "problem"
    protected = problem / "held_out"
    (protected / "subdir").mkdir(parents=True)
    (protected / "report").write_text("protected")
    (problem / "report").write_text("public")
    other = tmp_path / "container" / "subdir"
    other.mkdir(parents=True)
    path_link = problem / "link"
    root_link = tmp_path / "root_link"
    make_symlink(path_link, protected / "subdir")
    make_symlink(root_link, other)
    path = path_link / ".." / ("held_out/report" if held_out else "report")
    problem_arg = root_link / ".." / "problem" if aliased_problem else problem
    assert path.read_text() == ("protected" if held_out else "public")
    assert problem_arg.resolve() == problem.resolve()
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
