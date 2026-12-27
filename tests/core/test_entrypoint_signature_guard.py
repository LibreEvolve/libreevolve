"""Offline tests for the optional AST entrypoint contract."""

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.consistency_check import (
    ConsistencyCheckPolicy,
    EntrypointSignatureSpec,
    check_workspace_consistency,
)


def workspace(source):
    return CandidateWorkspace(files={"main.py": source}, primary_file="main.py")


def spec(source, name="solve"):
    return EntrypointSignatureSpec.from_seed(workspace(source), name)


@pytest.mark.parametrize("candidate", [
    "def solve(a, b=1, c=2):\n    return a\n",
    "def solve(a=0, *args, **kwargs):\n    return 42\n",
    "def solve(a, b=1):\n    return a + b\n",
])
def test_compatible_widening_and_body_changes(candidate):
    contract = spec("def solve(a, b=1):\n    pass\n")
    assert check_workspace_consistency(workspace(candidate), entrypoint=contract).status == "passed"


@pytest.mark.parametrize("candidate", [
    "def other(a, b=1):\n    pass\n",
    "def solve(a, b):\n    pass\n",
    "def solve(a):\n    pass\n",
    "def solve(a, b=1, *, extra):\n    pass\n",
    "async def solve(a, b=1):\n    pass\n",
])
def test_incompatible_or_missing(candidate):
    contract = spec("def solve(a, b=1):\n    pass\n")
    report = check_workspace_consistency(workspace(candidate), entrypoint=contract)
    [diagnostic] = report.diagnostics
    assert report.rejects and diagnostic.kind == "entrypoint_signature_mismatch"
    assert diagnostic.path == "main.py" and diagnostic.symbol == "solve"
    assert check_workspace_consistency(workspace(candidate)).status == "passed"
    assert not check_workspace_consistency(workspace(candidate), entrypoint=contract,
        policy=ConsistencyCheckPolicy(fail_fast=False)).rejects


def test_required_keyword_only_and_variadics():
    contract = spec("def solve(a, /, *args, key, **kwargs):\n    pass\n")
    assert (contract.min_positional_args, contract.max_positional_args) == (1, None)
    assert contract.required_kwonly_args == frozenset({"key"})
    assert check_workspace_consistency(workspace("def solve(a, /, *args, key=None):\n pass\n"), entrypoint=contract).status == "passed"
    assert check_workspace_consistency(workspace("def solve(a, /, *, key):\n pass\n"), entrypoint=contract).status == "failed"


@pytest.mark.parametrize("decorator,seed,candidate", [
    ("", "self, x", "self, x, y=1"),
    ("@classmethod\n    ", "cls, x", "cls, x, y=1"),
    ("@staticmethod\n    ", "x", "x, y=1"),
])
def test_method_receivers(decorator, seed, candidate):
    source = f"class Solver:\n    {decorator}def run({seed}):\n        pass\n"
    contract = spec(source, "Solver.run")
    assert (contract.min_positional_args, contract.max_positional_args) == (1, 1)
    changed = f"class Solver:\n    {decorator}def run({candidate}):\n        pass\n"
    assert check_workspace_consistency(workspace(changed), entrypoint=contract).status == "passed"


def test_static_only_and_syntax_diagnostics():
    source = "raise RuntimeError('must not run')\ndef solve(x):\n    pass\n"
    contract = spec(source)
    assert check_workspace_consistency(workspace(source), entrypoint=contract).status == "passed"
    report = check_workspace_consistency(workspace("def solve(:\n pass\n"), entrypoint=contract)
    assert [d.kind for d in report.diagnostics] == ["syntax_error"]


def test_deleted_file_and_invalid_seed():
    contract = spec("def solve():\n pass\n")
    report = check_workspace_consistency(CandidateWorkspace(files={"other.py": "pass\n"}, primary_file="other.py"), entrypoint=contract)
    assert [d.kind for d in report.diagnostics] == ["entrypoint_signature_mismatch"]
    with pytest.raises(ValueError):
        spec("def other():\n pass\n")
    with pytest.raises(SyntaxError):
        spec("def solve(:\n pass\n")


def test_async_seed_and_required_keyword_changes():
    contract = spec("async def solve(a, *, key):\n pass\n")
    assert contract.async_required
    assert check_workspace_consistency(workspace("async def solve(a, *, key=1):\n pass\n"), entrypoint=contract).status == "passed"
    assert check_workspace_consistency(workspace("def solve(a, *, key):\n pass\n"), entrypoint=contract).status == "failed"
    assert check_workspace_consistency(workspace("async def solve(a, *, key, other):\n pass\n"), entrypoint=contract).status == "failed"


def test_explicit_file_and_skipped_budget():
    from libreevolve.core.consistency_check import ConsistencyCheckPolicy

    seed = CandidateWorkspace(files={"main.py": "pass\n", "solver.py": "def run():\n pass\n"}, primary_file="main.py")
    contract = EntrypointSignatureSpec.from_seed(seed, "run", file_path="solver.py")
    report = check_workspace_consistency(seed, entrypoint=contract, policy=ConsistencyCheckPolicy(max_files=1))
    assert report.status == "skipped" and not report.rejects
