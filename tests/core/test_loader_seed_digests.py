"""Declared seed digests in ``seed_policy.yaml`` are checked against real seed bytes."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    ConstructorRole,
    problem_seed_workspace,
    workspace_sha256,
)
from libreevolve.problems.loader import (
    SeedDigestError,
    SeedDigestFailure,
    load_problem,
)

SEED_CODE = "def solve():\n    return 1\n"


def _make(tmp_path: Path) -> Path:
    d = tmp_path / "problem"
    d.mkdir()
    (d / "task_description.txt").write_text("test task")
    (d / "metrics.yaml").write_text(yaml.dump({"metrics": [
        {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}]}))
    (d / "validate.py").write_text("def evaluate(c): return {'score': 1.0, 'is_valid': True}")
    seeds = d / "initial_programs"
    seeds.mkdir()
    (seeds / "seed.py").write_bytes(SEED_CODE.encode("utf-8"))
    return d


def _file_digest(code: str = SEED_CODE, name: str = "seed.py") -> str:
    return workspace_sha256(CandidateWorkspace({name: code}, name))


def _policy(d: Path, policy: dict) -> None:
    (d / "initial_programs" / "seed_policy.yaml").write_text(yaml.safe_dump(policy))


def test_matching_digest_loads_and_records_verified_identity(tmp_path):
    d = _make(tmp_path)
    digest = _file_digest()
    _policy(d, {"seed_digests": {"seed.py": digest}})

    problem = load_problem(d)

    source = problem.initial_workspace_sources[0]
    assert source["seed_sha256"] == digest
    assert source["seed_digest_status"] == "verified"
    assert problem.initial_workspace_policy["seed_digests"] == {"seed.py": digest}
    # The declared digest is the same canonical identity main's helpers compute.
    identity = ArtifactIdentity.from_problem_seed(problem, 0, ConstructorRole.RAW, "seed-0")
    assert identity.sha256 == digest
    identity.verify_workspace(problem_seed_workspace(problem, 0))


def test_directory_seed_digest_matches_workspace_sha256(tmp_path):
    d = _make(tmp_path)
    (d / "initial_programs" / "seed.py").unlink()
    ws = d / "initial_programs" / "ws"
    ws.mkdir()
    (ws / "main.py").write_bytes(SEED_CODE.encode("utf-8"))
    (ws / "helper.py").write_bytes(b"X = 2\n")
    expected = workspace_sha256(
        CandidateWorkspace({"main.py": SEED_CODE, "helper.py": "X = 2\n"}, "main.py")
    )
    _policy(d, {"seed_digests": {"ws": expected}, "primary_file": "main.py"})

    problem = load_problem(d)

    assert problem.initial_workspace_sources[0]["seed_digest_status"] == "verified"
    assert problem.initial_workspace_sources[0]["seed_sha256"] == expected


def test_changed_seed_bytes_fail_with_mismatch(tmp_path):
    d = _make(tmp_path)
    _policy(d, {"seed_digests": {"seed.py": _file_digest()}})
    (d / "initial_programs" / "seed.py").write_text(SEED_CODE + "# edited\n")

    with pytest.raises(SeedDigestError) as info:
        load_problem(d)

    assert info.value.code is SeedDigestFailure.MISMATCH
    assert info.value.seed == "seed.py"
    assert isinstance(info.value, ValueError)


def test_declared_seed_that_is_absent_fails_as_missing(tmp_path):
    d = _make(tmp_path)
    _policy(d, {"seed_digests": {"seed.py": _file_digest(), "gone.py": _file_digest()}})

    with pytest.raises(SeedDigestError) as info:
        load_problem(d)

    assert info.value.code is SeedDigestFailure.SEED_MISSING
    assert info.value.seed == "gone.py"


def test_declared_seed_excluded_by_policy_fails_as_missing(tmp_path):
    d = _make(tmp_path)
    (d / "initial_programs" / "other.py").write_text("y = 2\n")
    _policy(d, {
        "exclude": ["seed.py"],
        "seed_digests": {"seed.py": _file_digest()},
    })

    with pytest.raises(SeedDigestError) as info:
        load_problem(d)

    assert info.value.code is SeedDigestFailure.SEED_MISSING


def test_required_digests_reject_undeclared_seed(tmp_path):
    d = _make(tmp_path)
    (d / "initial_programs" / "other.py").write_text("y = 2\n")
    _policy(d, {
        "require_seed_digests": True,
        "seed_digests": {"seed.py": _file_digest()},
    })

    with pytest.raises(SeedDigestError) as info:
        load_problem(d)

    assert info.value.code is SeedDigestFailure.UNDECLARED
    assert info.value.seed == "other.py"


def test_required_digests_without_any_declaration_fail_closed(tmp_path):
    d = _make(tmp_path)
    _policy(d, {"require_seed_digests": True})

    with pytest.raises(SeedDigestError) as info:
        load_problem(d)

    assert info.value.code is SeedDigestFailure.UNDECLARED


def test_optional_digests_mark_undeclared_seeds(tmp_path):
    d = _make(tmp_path)
    (d / "initial_programs" / "other.py").write_text("y = 2\n")
    _policy(d, {"seed_digests": {"seed.py": _file_digest()}})

    problem = load_problem(d)

    status = {
        src["seed_source_path"]: src["seed_digest_status"]
        for src in problem.initial_workspace_sources
    }
    assert status == {
        "initial_programs/other.py": "undeclared",
        "initial_programs/seed.py": "verified",
    }
    assert "require_seed_digests" not in problem.initial_workspace_policy


def test_no_digest_policy_leaves_records_unchanged(tmp_path):
    d = _make(tmp_path)

    problem = load_problem(d)

    assert "seed_sha256" not in problem.initial_workspace_sources[0]
    assert "seed_digests" not in problem.initial_workspace_policy


@pytest.mark.parametrize(
    "digests",
    [
        {"seed.py": "A" * 64},
        {"seed.py": "0" * 63},
        {"seed.py": 7},
        {"seed.py": None},
        {"sub/seed.py": "0" * 64},
        {"..": "0" * 64},
        {"seed_policy.yaml": "0" * 64},
        ["seed.py"],
    ],
)
def test_malformed_digest_declarations_are_rejected(tmp_path, digests):
    d = _make(tmp_path)
    _policy(d, {"seed_digests": digests})

    with pytest.raises(ValueError, match="seed_digests") as info:
        load_problem(d)

    assert not isinstance(info.value, SeedDigestError)


@pytest.mark.parametrize("value", ["yes", 1, None, "true"])
def test_require_seed_digests_must_be_boolean(tmp_path, value):
    d = _make(tmp_path)
    _policy(d, {"require_seed_digests": value})

    with pytest.raises(ValueError, match="require_seed_digests"):
        load_problem(d)
