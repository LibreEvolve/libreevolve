"""CPU/memory-limited validator and command-policy children never dump core (#645).

Every test launches a real local subprocess.  They are POSIX-only because
``RLIMIT_CORE`` does not exist on Windows, where core-dump suppression is a
no-op (Windows has no core files; its Job Object limits are unchanged).

The assertions never depend on the host ``kernel.core_pattern``: each child
reports its own ``getrlimit(RLIMIT_CORE)`` (and, on Linux, the dumpable flag),
and the crash tests additionally assert that no ``core*`` file appears in the
working directory the child died in.  That file check is only a meaningful
negative when ``core_pattern`` writes into the working directory, which
:func:`_core_pattern_writes_to_cwd` reports; it is asserted either way.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from libreevolve.core.compute_budget import (
    EvaluatorResourceBudget,
    EvaluatorResourceCaps,
    posix_rlimit_launch_args,
)
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="RLIMIT_CORE is POSIX only; core-dump suppression is a no-op on Windows",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_MODULE = REPO_ROOT / "libreevolve" / "core" / "external_command_policy.py"
ZYGOTE_MODULE = REPO_ROOT / "libreevolve" / "core" / "warm_worker_zygote.py"

_LINUX = sys.platform.startswith("linux")


def _neg_signals(*names: str) -> set[int]:
    # POSIX-only signal names are looked up lazily so this module still
    # imports (and its tests skip with a reason) on Windows.
    return {-int(sig) for sig in (getattr(signal, n, None) for n in names) if sig is not None}


_CPU_KILL_SIGNALS = _neg_signals("SIGKILL", "SIGXCPU")
_ABORT_SIGNALS = _neg_signals("SIGABRT")

# Reports the child's own limits.  PR_GET_DUMPABLE is 3 on Linux.
_PROBE = (
    "import json,resource,sys\n"
    "out={'core':list(resource.getrlimit(resource.RLIMIT_CORE)),"
    "'cpu':list(resource.getrlimit(resource.RLIMIT_CPU))}\n"
    "if sys.platform.startswith('linux'):\n"
    "    import ctypes\n"
    "    out['dumpable']=ctypes.CDLL(None,use_errno=True).prctl(3,0,0,0,0)\n"
    "print(json.dumps(out))\n"
)


def _core_pattern_writes_to_cwd() -> bool:
    try:
        pattern = Path("/proc/sys/kernel/core_pattern").read_text().strip()
    except OSError:
        return False
    return bool(pattern) and not pattern.startswith("|") and "/" not in pattern


def _core_files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.startswith("core"))


# -- cold launch bootstrap (compute_budget.POSIX_RLIMIT_BOOTSTRAP) -------------


def test_bootstrap_child_sees_zero_core_limit_when_limited(tmp_path):
    args = posix_rlimit_launch_args(
        [sys.executable, "-c", _PROBE],
        cpu_time_sec=30,
        memory_bytes=None,
        python_executable=sys.executable,
    )
    out = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout)
    assert report["core"] == [0, 0]
    assert report["cpu"][0] == 30
    if _LINUX:
        # Plain exec resets dumpable to 1; only the evaluator runners clear it.
        assert report["dumpable"] == 1


def test_unlimited_launch_is_not_wrapped_and_core_limit_untouched(tmp_path):
    import resource

    args = [sys.executable, "-c", _PROBE]
    assert posix_rlimit_launch_args(
        args, cpu_time_sec=None, memory_bytes=None, python_executable=sys.executable
    ) == args
    out = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    report = json.loads(out.stdout)
    assert report["core"] == list(resource.getrlimit(resource.RLIMIT_CORE))


@pytest.mark.parametrize(
    "body, expected",
    [
        ("while True: pass\n", _CPU_KILL_SIGNALS),
        ("import os; os.abort()\n", _ABORT_SIGNALS),
    ],
    ids=["cpu_limit", "abort"],
)
def test_bootstrap_crashing_child_leaves_no_core_file(tmp_path, body, expected):
    args = posix_rlimit_launch_args(
        [sys.executable, "-c", body],
        cpu_time_sec=1,
        memory_bytes=None,
        python_executable=sys.executable,
    )
    out = subprocess.run(args, cwd=tmp_path, capture_output=True, timeout=60)
    assert out.returncode in expected
    assert _core_files(tmp_path) == []


# -- evaluator validator runners ------------------------------------------------


def _problem(validate_src: str) -> tuple[Problem, Path]:
    d = Path(tempfile.mkdtemp())
    (d / "validate.py").write_text(validate_src, encoding="utf-8")
    return (
        Problem(
            name="t",
            task_description="t",
            metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=d / "validate.py",
            initial_programs=[],
            problem_dir=d,
        ),
        d,
    )


def _evaluate(validate_src: str, *, cpu_sec: int | None):
    p, d = _problem(validate_src)
    try:
        budget = (
            EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempt_cpu_sec=cpu_sec))
            if cpu_sec is not None
            else None
        )
        return CascadeEvaluator(p, timeout_sec=60, resource_budget=budget).evaluate(
            "x = 1", None
        )
    finally:
        shutil.rmtree(d)


def _probe_validator(report_path: Path) -> str:
    return textwrap.dedent(
        f"""
        import json, resource, sys
        def evaluate(c):
            out = {{'core': list(resource.getrlimit(resource.RLIMIT_CORE)),
                   'cpu': list(resource.getrlimit(resource.RLIMIT_CPU))}}
            if sys.platform.startswith('linux'):
                import ctypes
                out['dumpable'] = ctypes.CDLL(None, use_errno=True).prctl(3, 0, 0, 0, 0)
            with open({str(report_path)!r}, 'w') as fh:
                json.dump(out, fh)
            return {{'score': 1.0, 'is_valid': True}}
        """
    )


def test_cpu_limited_validator_sees_zero_core_limit_and_not_dumpable(tmp_path):
    report_path = tmp_path / "probe.json"
    result = _evaluate(_probe_validator(report_path), cpu_sec=30)
    assert result.is_valid, result.error
    report = json.loads(report_path.read_text())
    assert report["core"] == [0, 0]
    assert report["cpu"][0] == 30
    if _LINUX:
        assert report["dumpable"] == 0


def test_validator_without_budget_inherits_host_limits(tmp_path):
    import resource

    host_cpu = resource.getrlimit(resource.RLIMIT_CPU)
    report_path = tmp_path / "probe.json"
    result = _evaluate(_probe_validator(report_path), cpu_sec=None)
    assert result.is_valid, result.error
    report = json.loads(report_path.read_text())
    assert report["cpu"] == list(host_cpu)
    assert report["core"] == list(resource.getrlimit(resource.RLIMIT_CORE))
    if _LINUX:
        # A launcher can impose a finite CPU limit even without an evaluator
        # budget. The Linux runner suppresses dumps for that limit too.
        assert report["dumpable"] == (1 if host_cpu[0] == resource.RLIM_INFINITY else 0)


def test_cpu_limited_validator_leaves_no_core_and_keeps_cpu_failure(tmp_path):
    witness = tmp_path / "witness"
    witness.mkdir()
    result = _evaluate(
        textwrap.dedent(
            f"""
            import os
            def evaluate(c):
                os.chdir({str(witness)!r})
                while True:
                    pass
            """
        ),
        cpu_sec=1,
    )
    assert result.is_valid is False
    assert result.error != "timeout"
    assert "cpu_time" in result.metadata["resource_accounting"]["limit_hits"]
    assert _core_files(witness) == []


def test_aborting_cpu_limited_validator_leaves_no_core_and_keeps_failure(tmp_path):
    def src(witness: Path) -> str:
        witness.mkdir()
        return textwrap.dedent(
            f"""
            import os
            def evaluate(c):
                os.chdir({str(witness)!r})
                os.abort()
            """
        )

    capped_dir = tmp_path / "capped"
    capped = _evaluate(src(capped_dir), cpu_sec=30)
    assert capped.is_valid is False
    assert _core_files(capped_dir) == []
    # An uncapped run (no suppression; it may dump where the host allows it)
    # fails with the same reason: suppression does not change classification.
    uncapped = _evaluate(src(tmp_path / "uncapped"), cpu_sec=None)
    assert capped.error == uncapped.error
    assert capped.error != "timeout"
    assert "cpu_time" not in capped.metadata["resource_accounting"]["limit_hits"]


# -- warm-worker zygote fork path ----------------------------------------------


def test_warm_zygote_rlimits_also_zero_core_limit(tmp_path):
    code = textwrap.dedent(
        f"""
        import importlib.util, json, resource, sys
        spec = importlib.util.spec_from_file_location("_z", {str(ZYGOTE_MODULE)!r})
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        mod._apply_rlimits({{"RLIMIT_CPU": 30}})
        print(json.dumps(list(resource.getrlimit(resource.RLIMIT_CORE))))
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [0, 0]


# -- external command policy children -------------------------------------------

_POLICY_RUNNER = """
import importlib.util
import json
import sys

module_path, policy_path, telemetry_path, body_path, result_path = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("_libreevolve_policy", module_path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
with open(policy_path, encoding="utf-8") as handle:
    policy = json.load(handle)
with open(body_path, encoding="utf-8") as handle:
    body = handle.read()
module.install_external_command_policy(policy, telemetry_path)
namespace = {}
exec(compile(body, "validator.py", "exec"), namespace)
result = namespace["evaluate"]()
with open(result_path, "w", encoding="utf-8") as handle:
    json.dump(result, handle)
"""


def _run_policy_validator(tmp_path: Path, body: str, policy: dict) -> dict:
    work = tmp_path / "runner"
    work.mkdir()
    (work / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    (work / "validator.py").write_text(textwrap.dedent(body), encoding="utf-8")
    subprocess.run(
        [
            sys.executable,
            "-c",
            _POLICY_RUNNER,
            str(POLICY_MODULE),
            str(work / "policy.json"),
            str(work / "telemetry.json"),
            str(work / "validator.py"),
            str(work / "result.json"),
        ],
        check=True,
        timeout=120,
        cwd=work,
    )
    return json.loads((work / "result.json").read_text(encoding="utf-8"))


def test_policy_limited_child_sees_zero_core_limit(tmp_path):
    probe_out = tmp_path / "probe.json"
    body = f"""
import subprocess, sys
PROBE = {_PROBE!r}
def evaluate():
    subprocess.run([sys.executable, '-c', PROBE], check=True,
                   stdout=open({str(probe_out)!r}, 'w'))
    return {{'ok': True}}
"""
    result = _run_policy_validator(tmp_path, body, {"mode": "allow", "cpu_seconds": 30})
    assert result == {"ok": True}
    report = json.loads(probe_out.read_text())
    assert report["cpu"][0] == 30
    assert report["core"] == [0, 0]


def test_policy_without_limits_leaves_child_core_limit_alone(tmp_path):
    import resource

    probe_out = tmp_path / "probe.json"
    body = f"""
import subprocess, sys
PROBE = {_PROBE!r}
def evaluate():
    subprocess.run([sys.executable, '-c', PROBE], check=True,
                   stdout=open({str(probe_out)!r}, 'w'))
    return {{'ok': True}}
"""
    _run_policy_validator(tmp_path, body, {"mode": "allow"})
    report = json.loads(probe_out.read_text())
    assert report["core"] == list(resource.getrlimit(resource.RLIMIT_CORE))


@pytest.mark.parametrize(
    "child, expected",
    [
        ("while True: pass", sorted(_CPU_KILL_SIGNALS)),
        ("import os; os.abort()", sorted(_ABORT_SIGNALS)),
    ],
    ids=["cpu_limit", "abort"],
)
def test_policy_crashing_child_leaves_no_core_file(tmp_path, child, expected):
    witness = tmp_path / "witness"
    witness.mkdir()
    body = f"""
import subprocess, sys
def evaluate():
    proc = subprocess.run([sys.executable, '-c', {child!r}], cwd={str(witness)!r})
    return {{'returncode': proc.returncode}}
"""
    result = _run_policy_validator(tmp_path, body, {"mode": "allow", "cpu_seconds": 1})
    assert result["returncode"] in expected
    assert _core_files(witness) == []
