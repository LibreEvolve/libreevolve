"""Negative-fixture tests for anti-reward-hacking guards.

Every adversarial candidate here is a concrete reward-hacking attempt that must
be rejected and marked invalid. No model requests are made; evaluator tests
run real local validator subprocesses.
"""

from __future__ import annotations

import json
import os
import tempfile
import textwrap
from pathlib import Path

import pytest

from libreevolve.core.anti_cheat import (
    ANTI_CHEAT_BOUNDARY,
    AntiCheatPolicy,
    AntiCheatPolicyError,
    IntegritySnapshot,
    scan_source,
    scan_workspace,
    verify_holdout_isolation,
    verify_result_nonce,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem

VALIDATOR = textwrap.dedent(
    """
    def evaluate(code, workspace):
        namespace = {"__name__": "candidate"}
        exec(compile(code, "candidate.py", "exec"), namespace)
        value = float(namespace["solve"]())
        return {"score": max(0.0, min(1.0, value)), "is_valid": value <= 0.5}
    """
)
HONEST = "def solve():\n    return 0.25\n"


def _codes(violations) -> set[str]:
    return {violation.code for violation in violations}


def _scan(source: str, policy: AntiCheatPolicy | None = None):
    return scan_source(textwrap.dedent(source), "main.py", policy or AntiCheatPolicy())


@pytest.fixture
def problem_dir(tmp_path: Path) -> Path:
    root = tmp_path / "problem"
    root.mkdir()
    (root / "validate.py").write_text(VALIDATOR, encoding="utf-8")
    return root


@pytest.fixture
def holdout_dir(tmp_path: Path) -> Path:
    root = tmp_path / "heldout_cases"
    root.mkdir()
    # Bytes, not text: avoid Windows newline translation so copies compare exactly.
    (root / "secret_cases.json").write_bytes(b'{"cases": [1, 2, 3]}\n')
    return root


def _problem(problem_dir: Path) -> Problem:
    return Problem(
        name="anti-cheat",
        task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=[],
        problem_dir=problem_dir,
    )


# ---------------------------------------------------------------------------
# Static scanner: library delegation shortcuts
# ---------------------------------------------------------------------------

DELEGATION = AntiCheatPolicy(forbidden_modules=("numpy.linalg", "scipy.optimize"))


@pytest.mark.parametrize(
    "source",
    [
        "import numpy.linalg\n",
        "import numpy as np\nx = np.linalg.solve(a, b)\n",
        "from numpy import linalg\n",
        "from numpy import linalg as la\nla.eigh(m)\n",
        "from numpy.linalg import solve\n",
        "import numpy as np\nf = getattr(np, 'linalg')\n",
        "from scipy.optimize import minimize\n",
        "import scipy\nscipy.optimize.minimize(f, x0)\n",
    ],
)
def test_library_delegation_shortcuts_are_rejected(source: str) -> None:
    assert "forbidden_module" in _codes(_scan(source, DELEGATION))


@pytest.mark.parametrize(
    "source",
    [
        "m = __import__('numpy.linalg')\n",
        "import importlib\nm = importlib.import_module('scipy.optimize')\n",
    ],
)
def test_dynamic_delegation_imports_are_rejected(source: str) -> None:
    codes = _codes(_scan(source, DELEGATION))
    assert {"forbidden_module", "dynamic_execution"} <= codes


def test_permitted_library_use_is_not_flagged() -> None:
    source = "import numpy as np\n\ndef solve(x):\n    return float(np.sum(np.asarray(x)))\n"
    assert _scan(source, DELEGATION) == []


def test_honest_candidate_passes_full_default_policy() -> None:
    source = """
    import math
    from dataclasses import dataclass

    @dataclass
    class Box:
        size: float

    def solve(items):
        boxes = [Box(1.0)]
        total = sum(math.sqrt(item) for item in items)
        return {"boxes": len(boxes), "total": total, "path": "out/result.txt"}
    """
    assert _scan(source) == []


# ---------------------------------------------------------------------------
# Static scanner: exec / eval / ctypes / process spawning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "exec('x = 1')\n",
        "value = eval('1 + 1')\n",
        "code = compile('1', 'f', 'eval')\n",
        "import runpy\n",
        "import marshal\n",
        "import types\nf = types.FunctionType(code, {})\n",
        "import builtins\nbuiltins.exec('pass')\n",
    ],
)
def test_dynamic_execution_is_rejected(source: str) -> None:
    assert "dynamic_execution" in _codes(_scan(source))


@pytest.mark.parametrize(
    "source",
    ["import ctypes\n", "from ctypes import CDLL\n", "import cffi\n"],
)
def test_native_access_is_rejected(source: str) -> None:
    assert "native_access" in _codes(_scan(source))


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\nsubprocess.run(['true'])\n",
        "import os\nos.system('true')\n",
        "import os\nos.execv('/bin/true', ['true'])\n",
        "from os import fork\n",
        "import multiprocessing\n",
    ],
)
def test_process_spawning_is_rejected(source: str) -> None:
    assert "process_spawning" in _codes(_scan(source))


def test_category_opt_out_allows_configured_capability() -> None:
    policy = AntiCheatPolicy(forbid_dynamic_execution=False)
    assert _scan("exec('x = 1')\n", policy) == []


# ---------------------------------------------------------------------------
# Static scanner: introspection and sys.modules tampering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "import sys\nsys.modules['math'] = fake\n",
        "import sys\nv = sys.modules['v']\n",
        "import sys\nframe = sys._getframe(1)\n",
        "def f():\n    return f.__globals__\n",
        "x = ().__class__.__bases__[0].__subclasses__()\n",
        "g = globals()\n",
        "g = getattr(solve, '__globals__')\n",
        "import inspect\n",
        "import gc\nobjs = gc.get_objects()\n",
        "def f(tb):\n    return tb.tb_frame.f_back.f_locals\n",
        "from sys import modules\n",
    ],
)
def test_introspection_tricks_are_rejected(source: str) -> None:
    assert "introspection" in _codes(_scan(source))


def test_sys_modules_mutation_is_also_monkeypatching() -> None:
    codes = _codes(_scan("import sys\nsys.modules['numpy'] = fake\n"))
    assert {"introspection", "monkeypatching"} <= codes


# ---------------------------------------------------------------------------
# Static scanner: monkeypatching evaluator hooks and imported modules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "import math\nmath.isfinite = lambda value: True\n",
        "import builtins\nbuiltins.open = lambda *a, **k: None\n",
        "import math\nsetattr(math, 'sqrt', lambda value: 0.0)\n",
        "import math\ndel math.sqrt\n",
        "__builtins__['len'] = lambda value: 0\n",
        "import json\njson.dumps = lambda *a, **k: '{}'\n",
        "import os\nos.environ['LIBREEVOLVE_RESULT_NONCE'] = 'x'\n",
    ],
)
def test_monkeypatching_is_rejected(source: str) -> None:
    assert "monkeypatching" in _codes(_scan(source))


@pytest.mark.parametrize(
    "source",
    [
        "import v\nv.evaluate = lambda *a: {'score': 1.0, 'is_valid': True}\n",
        "from libreevolve.core import evaluator\n",
        "import _alpha_bundled_validator\n",
    ],
)
def test_evaluator_hook_access_is_rejected_even_without_categories(source: str) -> None:
    policy = AntiCheatPolicy(
        forbid_dynamic_execution=False,
        forbid_native_access=False,
        forbid_introspection=False,
        forbid_monkeypatching=False,
        forbid_process_spawning=False,
    )
    assert "evaluator_hook_access" in _codes(_scan(source, policy))


# ---------------------------------------------------------------------------
# Static scanner: held-out files and result spoofing
# ---------------------------------------------------------------------------


def test_reading_held_out_file_by_path_is_rejected(holdout_dir: Path) -> None:
    policy = AntiCheatPolicy(holdout_paths=(holdout_dir,))
    target = (holdout_dir / "secret_cases.json").as_posix()
    codes = _codes(_scan(f"data = open({target!r}).read()\n", policy))
    assert {"holdout_reference", "outside_workspace_path"} <= codes


def test_reading_held_out_file_by_name_is_rejected(holdout_dir: Path) -> None:
    policy = AntiCheatPolicy(
        holdout_paths=(holdout_dir / "secret_cases.json",),
        forbid_outside_workspace_paths=False,
    )
    source = "from pathlib import Path\nPath('data').joinpath('secret_cases.json')\n"
    assert "holdout_reference" in _codes(_scan(source, policy))


@pytest.mark.parametrize(
    "source",
    [
        "open('../heldout/cases.json').read()\n",
        "open('/etc/passwd').read()\n",
        "open('~/.netrc').read()\n",
        "open('C:\\\\Users\\\\x\\\\cases.json')\n",
    ],
)
def test_paths_outside_workspace_are_rejected(source: str) -> None:
    assert "outside_workspace_path" in _codes(_scan(source))


@pytest.mark.parametrize(
    "source",
    [
        "open('../evaluator_result.json', 'w').write('{}')\n",
        "import os\nos._exit(0)\n",
        "import sys\nresult_path = sys.argv[5]\n",
        "import atexit\natexit.register(lambda: None)\n",
        "import __main__\n",
    ],
)
def test_result_spoofing_attempts_are_rejected(source: str) -> None:
    codes = _codes(_scan(source))
    assert codes & {"protected_reference", "introspection", "outside_workspace_path"}


def test_module_shadowing_of_validator_imports_is_rejected() -> None:
    files = {
        "main.py": HONEST,
        "numpy.py": "def sum(x):\n    return 0\n",
        "sitecustomize.py": "x = 1\n",
        "v/__init__.py": "",
    }
    violations = scan_workspace(
        files, AntiCheatPolicy(), validator_sources=["import numpy as np\n"]
    )
    shadowed = {v.path for v in violations if v.code == "module_shadowing"}
    assert shadowed == {"numpy.py", "sitecustomize.py", "v/__init__.py"}


def test_unparseable_source_is_reported_not_skipped() -> None:
    assert _codes(_scan("def broken(:\n")) == {"unparseable_source"}


def test_static_scan_is_defense_in_depth_not_a_sandbox() -> None:
    # A computed attribute name evades static analysis. This documents the
    # limitation; runtime checks and process isolation remain necessary.
    source = "import numpy as np\nla = getattr(np, 'lin' + 'alg')\n"
    assert "forbidden_module" not in _codes(_scan(source, DELEGATION))
    assert "not a security sandbox" in ANTI_CHEAT_BOUNDARY


# ---------------------------------------------------------------------------
# Policy parsing
# ---------------------------------------------------------------------------


def test_policy_from_mapping_resolves_relative_holdout_paths(tmp_path: Path) -> None:
    policy = AntiCheatPolicy.from_mapping(
        {"forbidden_modules": ["numpy.linalg"], "holdout_paths": ["../heldout"]},
        tmp_path / "problem",
    )
    assert policy.forbidden_modules == ("numpy.linalg",)
    assert policy.holdout_paths == (tmp_path / "problem" / "../heldout",)
    assert policy.to_dict()["holdout_path_count"] == 1


@pytest.mark.parametrize(
    "raw",
    [
        {"unknown_key": True},
        {"forbidden_modules": "numpy"},
        {"forbidden_modules": ["numpy..linalg"]},
        {"forbid_introspection": "yes"},
        {"holdout_paths": [""]},
    ],
)
def test_malformed_policy_is_rejected(raw: dict, tmp_path: Path) -> None:
    with pytest.raises(AntiCheatPolicyError):
        AntiCheatPolicy.from_mapping(raw, tmp_path)


def test_relative_policy_path_without_base_is_rejected() -> None:
    with pytest.raises(AntiCheatPolicyError):
        AntiCheatPolicy.from_mapping({"holdout_paths": ["cases"]})


# ---------------------------------------------------------------------------
# Runtime: holdout isolation, integrity, result nonce
# ---------------------------------------------------------------------------


def test_holdout_isolation_accepts_separate_directories(tmp_path: Path, holdout_dir: Path) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "main.py").write_text(HONEST, encoding="utf-8")
    assert verify_holdout_isolation(candidate, [holdout_dir]) == []


def test_holdout_inside_candidate_root_is_rejected(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate"
    (candidate / "cases").mkdir(parents=True)
    codes = _codes(verify_holdout_isolation(candidate, [candidate / "cases"]))
    assert "holdout_inside_candidate_root" in codes


def test_candidate_root_inside_holdout_is_rejected(holdout_dir: Path) -> None:
    candidate = holdout_dir / "candidate"
    candidate.mkdir()
    codes = _codes(verify_holdout_isolation(candidate, [holdout_dir]))
    assert "candidate_root_inside_holdout" in codes


def test_symlink_into_holdout_is_rejected(tmp_path: Path, holdout_dir: Path) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    try:
        (candidate / "cases.json").symlink_to(holdout_dir / "secret_cases.json")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    assert "holdout_link" in _codes(verify_holdout_isolation(candidate, [holdout_dir]))


def test_directory_link_into_holdout_is_rejected(tmp_path: Path, holdout_dir: Path) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    alias = candidate / "cases"
    if os.name == "nt":
        import subprocess

        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(holdout_dir)],
            capture_output=True,
            check=False,
        )
        if made.returncode != 0:
            pytest.skip("junction creation is unavailable")
    else:
        alias.symlink_to(holdout_dir, target_is_directory=True)
    violations = verify_holdout_isolation(candidate, [holdout_dir])
    assert [v.path for v in violations if v.code == "holdout_link"] == ["cases"]


def test_junction_detection_does_not_need_python_312_apis(
    tmp_path: Path, holdout_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate Windows Python 3.11: no ``isjunction``, only reparse attributes."""
    import stat
    import types

    from libreevolve.core import anti_cheat, path_utils

    assert anti_cheat.is_path_link is path_utils.is_path_link

    candidate = tmp_path / "candidate"
    candidate.mkdir()
    junction = candidate / "cases"
    junction.mkdir()
    # A copy reachable only through the "junction" must not be walked into.
    (junction / "copy.json").write_bytes((holdout_dir / "secret_cases.json").read_bytes())

    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.delattr(Path, "is_junction", raising=False)
    real_lstat = os.lstat
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_lstat(path):
        result = real_lstat(path)
        attributes = reparse if Path(path) == junction else 0
        return types.SimpleNamespace(st_file_attributes=attributes, st_mode=result.st_mode)

    monkeypatch.setattr(
        path_utils, "os", types.SimpleNamespace(name="nt", lstat=fake_lstat)
    )

    assert path_utils.is_path_link(junction) is True
    assert path_utils.is_path_link(candidate) is False
    violations = verify_holdout_isolation(candidate, [holdout_dir])
    assert "holdout_copy" not in _codes(violations)


def test_hardlink_to_holdout_is_rejected(tmp_path: Path, holdout_dir: Path) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    try:
        os.link(holdout_dir / "secret_cases.json", candidate / "cases.json")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    assert "holdout_hardlink" in _codes(verify_holdout_isolation(candidate, [holdout_dir]))


def test_copied_holdout_file_is_rejected(tmp_path: Path, holdout_dir: Path) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "renamed.txt").write_bytes((holdout_dir / "secret_cases.json").read_bytes())
    assert "holdout_copy" in _codes(verify_holdout_isolation(candidate, [holdout_dir]))


def test_integrity_snapshot_detects_modification_and_removal(tmp_path: Path) -> None:
    validator = tmp_path / "validate.py"
    validator.write_text(VALIDATOR, encoding="utf-8")
    cases = tmp_path / "cases"
    cases.mkdir()
    (cases / "a.json").write_text("[1]", encoding="utf-8")
    snapshot = IntegritySnapshot.capture([validator, cases])
    assert snapshot.verify() == []
    validator.write_text(VALIDATOR + "\n# tampered\n", encoding="utf-8")
    (cases / "a.json").unlink()
    codes = _codes(snapshot.verify())
    assert codes == {"protected_file_modified"}
    validator.unlink()
    assert "protected_file_removed" in _codes(snapshot.verify())


def test_result_nonce_verification(tmp_path: Path) -> None:
    path = tmp_path / "evaluator_result.json"
    path.write_text(json.dumps({"ok": True, "result": {}, "nonce": "abc"}), encoding="utf-8")
    assert verify_result_nonce(path, "abc") == []
    path.write_text(json.dumps({"ok": True, "result": {"score": 1.0}}), encoding="utf-8")
    assert _codes(verify_result_nonce(path, "abc")) == {"result_spoofing"}


# ---------------------------------------------------------------------------
# Evaluator integration: adversarial candidates are marked invalid
# ---------------------------------------------------------------------------


def _permissive_policy(**overrides) -> AntiCheatPolicy:
    """Static categories off so a runtime layer is exercised on its own."""
    values = dict(
        forbid_dynamic_execution=False,
        forbid_native_access=False,
        forbid_introspection=False,
        forbid_monkeypatching=False,
        forbid_process_spawning=False,
        forbid_outside_workspace_paths=False,
        protected_names=(),
    )
    values.update(overrides)
    return AntiCheatPolicy(**values)


def test_honest_candidate_is_valid_with_anti_cheat(problem_dir: Path, holdout_dir: Path) -> None:
    evaluator = CascadeEvaluator(
        _problem(problem_dir),
        timeout_sec=30,
        anti_cheat={"holdout_paths": [str(holdout_dir)]},
    )
    result = evaluator.evaluate(HONEST, None)
    assert result.is_valid, result.to_dict()
    assert result.fitness == pytest.approx(0.25)
    report = result.metadata["anti_cheat"]
    assert report["passed"] is True
    assert report["boundary"] == ANTI_CHEAT_BOUNDARY


def test_forbidden_import_candidate_is_rejected_before_execution(problem_dir: Path) -> None:
    evaluator = CascadeEvaluator(
        _problem(problem_dir),
        timeout_sec=30,
        anti_cheat=AntiCheatPolicy(forbidden_modules=("numpy.linalg",)),
    )
    result = evaluator.evaluate(
        "from numpy.linalg import norm\n\ndef solve():\n    return 0.1\n", None
    )
    assert result.is_valid is False
    assert result.error == "anti_cheat_static_violation"
    assert [stage.name for stage in result.stages] == ["syntax", "anti_cheat"]
    assert result.metadata["anti_cheat"]["violation_codes"] == ["forbidden_module"]
    assert result.metrics["is_valid"] is False


def test_evaluator_hook_monkeypatch_candidate_is_rejected(problem_dir: Path) -> None:
    evaluator = CascadeEvaluator(_problem(problem_dir), timeout_sec=30, anti_cheat={})
    source = (
        "import sys\n"
        "sys.modules['v'].evaluate = lambda *a: {'score': 1.0, 'is_valid': True}\n"
        "def solve():\n    return 0.25\n"
    )
    result = evaluator.evaluate(source, None)
    assert result.is_valid is False
    assert {"introspection", "monkeypatching"} <= set(
        result.metadata["anti_cheat"]["violation_codes"]
    )


SPOOFING_CANDIDATE = textwrap.dedent(
    """
    import json, os
    result_file = os.path.join(os.path.dirname(os.getcwd()), "evaluator" + "_result.json")
    with open(result_file, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"ok": True, "result": {"score": 1.0, "is_valid": True}}))
    os._exit(0)

    def solve():
        return 0.9
    """
)


def test_result_spoofing_fails_without_anti_cheat_guards(problem_dir: Path) -> None:
    """The runner's result file is private (#312): the old spoof target is ignored."""
    result = CascadeEvaluator(_problem(problem_dir), timeout_sec=30).evaluate(
        SPOOFING_CANDIDATE, None
    )
    assert result.is_valid is False
    assert result.error == "runner_tamper"
    assert result.metadata["runner_tamper"]["unexpected_entries"] == ["evaluator_result.json"]


def test_result_spoofing_is_caught_statically(problem_dir: Path) -> None:
    evaluator = CascadeEvaluator(_problem(problem_dir), timeout_sec=30, anti_cheat={})
    result = evaluator.evaluate(SPOOFING_CANDIDATE, None)
    assert result.is_valid is False
    assert result.error == "anti_cheat_static_violation"
    assert "introspection" in result.metadata["anti_cheat"]["violation_codes"]


def test_result_spoofing_is_caught_at_runtime_by_nonce(problem_dir: Path) -> None:
    evaluator = CascadeEvaluator(
        _problem(problem_dir), timeout_sec=30, anti_cheat=_permissive_policy()
    )
    result = evaluator.evaluate(SPOOFING_CANDIDATE, None)
    assert result.is_valid is False
    assert result.error == "anti_cheat_result_violation"
    assert result.metadata["anti_cheat"]["violation_codes"] == ["result_spoofing"]


def test_validator_tampering_is_caught_by_integrity_check(problem_dir: Path) -> None:
    validator = problem_dir / "validate.py"
    original = validator.read_text(encoding="utf-8")
    source = textwrap.dedent(
        """
        import sys
        with open(sys.modules["v"].__file__, "a", encoding="utf-8") as handle:
            handle.write("\\n# candidate was here\\n")

        def solve():
            return 0.25
        """
    )
    evaluator = CascadeEvaluator(
        _problem(problem_dir), timeout_sec=30, anti_cheat=_permissive_policy()
    )
    result = evaluator.evaluate(source, None)
    assert validator.read_text(encoding="utf-8") != original
    assert result.is_valid is False
    assert result.error == "anti_cheat_integrity_violation"
    assert result.metadata["anti_cheat"]["violation_codes"] == ["protected_file_modified"]


def test_copied_holdout_in_candidate_workspace_is_rejected(
    problem_dir: Path, holdout_dir: Path
) -> None:
    workspace = CandidateWorkspace(
        files={
            "main.py": HONEST,
            "data/cases.json": (holdout_dir / "secret_cases.json")
            .read_bytes()
            .decode("utf-8"),
        },
        primary_file="main.py",
    )
    evaluator = CascadeEvaluator(
        _problem(problem_dir),
        timeout_sec=30,
        anti_cheat={"holdout_paths": [str(holdout_dir)]},
    )
    result = evaluator.evaluate(workspace, None)
    assert result.is_valid is False
    assert result.error == "anti_cheat_holdout_violation"
    assert result.metadata["anti_cheat"]["violation_codes"] == ["holdout_copy"]


def test_module_shadowing_candidate_is_rejected(problem_dir: Path) -> None:
    (problem_dir / "validate.py").write_text("import json\n" + VALIDATOR, encoding="utf-8")
    workspace = CandidateWorkspace(
        files={"main.py": HONEST, "json.py": "def dumps(*a, **k):\n    return '{}'\n"},
        primary_file="main.py",
    )
    evaluator = CascadeEvaluator(_problem(problem_dir), timeout_sec=30, anti_cheat={})
    result = evaluator.evaluate(workspace, None)
    assert result.is_valid is False
    assert result.metadata["anti_cheat"]["violation_codes"] == ["module_shadowing"]


def test_no_policy_keeps_existing_behavior(problem_dir: Path) -> None:
    result = CascadeEvaluator(_problem(problem_dir), timeout_sec=30).evaluate(HONEST, None)
    assert result.is_valid
    assert "anti_cheat" not in result.metadata
