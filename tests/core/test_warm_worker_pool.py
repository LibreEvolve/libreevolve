"""Real-process tests for the opt-in warm evaluator worker pool (#352)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from libreevolve.core.compute_budget import posix_rlimit_launch_args
from libreevolve.core.warm_worker import (
    WarmEvaluatorPool,
    WarmWorkerConfig,
    parse_warm_launch,
    startup_env,
    warm_workers_supported,
)
from libreevolve.core.worker_pool import validate_worker_pool_report

pytestmark = pytest.mark.skipif(
    not warm_workers_supported(), reason="warm worker pool needs POSIX fork"
)

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


def _env(**extra: str) -> dict[str, str]:
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
           "PATH": os.environ.get("PATH", "")}
    env.update(extra)
    return env


def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    # A zombie still answers kill(0); check /proc where available.
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            return stat.read_text().split(")")[-1].split()[0] == "Z"
        except OSError:
            return True
    return False


@pytest.fixture
def pool():
    with WarmEvaluatorPool({"workers": 1}) as warm:
        yield warm


# --------------------------------------------------------------- eligibility


def test_parse_accepts_only_known_launch_shapes(tmp_path):
    script = _script(tmp_path, "s.py", "print(1)\n")
    assert parse_warm_launch([sys.executable, str(script), "a"]) == ([str(script), "a"], {})
    wrapped = posix_rlimit_launch_args(
        [sys.executable, str(script)], cpu_time_sec=2.5, memory_bytes=1 << 30,
        python_executable=sys.executable,
    )
    assert parse_warm_launch(wrapped) == (
        [str(script)], {"RLIMIT_CPU": 3, "RLIMIT_AS": 1 << 30})
    # Unknown wrappers, inline code, other interpreters and flags stay cold.
    assert parse_warm_launch([sys.executable, "-c", "print(1)"]) is None
    assert parse_warm_launch([sys.executable, "-c", "import os; os.execvp('x', [])",
                              "{}", sys.executable, str(script)]) is None
    assert parse_warm_launch(["/usr/bin/env", sys.executable, str(script)]) is None
    assert parse_warm_launch([sys.executable, "-I", str(script)]) is None
    assert parse_warm_launch([sys.executable, str(tmp_path / "missing.py")]) is None
    # The #330 restricted-worker launch shape must stay cold: per-process
    # network namespaces and limits cannot be reproduced by a reused worker.
    assert parse_warm_launch([sys.executable, "-I", "-B", "-c", "import sys", "{}"]) is None


def test_unrecognised_wrapper_is_declined_without_dispatch(pool, tmp_path):
    script = _script(tmp_path, "s.py", "print(1)\n")
    restricted = ["/usr/bin/env", "LIBREEVOLVE_RESTRICTED=1", sys.executable, str(script)]
    assert pool.try_run(restricted, cwd=tmp_path, env=_env(), timeout_sec=5) is None
    report = pool.report()
    assert report["physical_dispatches"] == 0
    assert report["warm_pool"]["declined_launches"] == 1
    assert report["warm_pool"]["zygotes_started"] == 0


def test_config_validation():
    with pytest.raises(ValueError):
        WarmWorkerConfig(workers=0)
    with pytest.raises(ValueError):
        WarmWorkerConfig(heartbeat_interval_seconds=3, lease_ttl_seconds=5)
    with pytest.raises(ValueError):
        WarmWorkerConfig.from_mapping({"bogus": 1})
    with pytest.raises(ValueError):
        WarmWorkerConfig(preload_modules=("os; import evil",))
    assert WarmWorkerConfig.from_mapping({"preload_modules": ["json"]}).preload_modules == ("json",)


def test_startup_env_selects_interpreter_startup_variables():
    env = {"PYTHONHASHSEED": "1", "LC_ALL": "C", "HOME": "/h", "PATH": "/bin", "X": "y"}
    assert startup_env(env) == {"PYTHONHASHSEED": "1", "LC_ALL": "C", "HOME": "/h"}


# ------------------------------------------------------------ cold fidelity

PROBE = """
import json, os, sys
data = sys.stdin.read()
print(json.dumps({
    "argv": sys.argv,
    "path": sys.path,
    "cwd": os.getcwd(),
    "env": dict(os.environ),
    "stdin": data,
    "stdout_encoding": sys.stdout.encoding,
    "hash": hash("libreevolve"),
    "main_file": __file__,
    "name": __name__,
    "spec": repr(__spec__),
}, sort_keys=True))
sys.stderr.write("to-stderr\\n")
sys.exit(int(sys.argv[1]))
"""


@pytest.mark.parametrize("via_symlink", [False, True])
def test_warm_child_matches_cold_process(pool, tmp_path, via_symlink):
    script = _script(tmp_path, "probe.py", PROBE)
    if via_symlink:
        link = tmp_path / "linked"
        link.symlink_to(tmp_path, target_is_directory=True)
        script = link / "probe.py"
    work = tmp_path / "work"
    work.mkdir()
    env = _env(PYTHONHASHSEED="7", LIBREEVOLVE_MARK="x")
    args = [sys.executable, str(script), "3"]
    cold = subprocess.run(args, cwd=work, env=env, input=b"in-data",
                          capture_output=True, timeout=60)
    warm = pool.try_run(args, cwd=work, env=env, timeout_sec=30, stdin_bytes=b"in-data")
    assert warm is not None
    assert warm.returncode == cold.returncode == 3
    assert warm.stderr == cold.stderr == b"to-stderr\n"
    assert json.loads(warm.stdout) == json.loads(cold.stdout)
    assert warm.timed_out is False


def test_uncaught_exception_exit_status_and_traceback(pool, tmp_path):
    script = _script(tmp_path, "boom.py", "raise RuntimeError('boom')\n")
    args = [sys.executable, str(script)]
    cold = subprocess.run(args, cwd=tmp_path, env=_env(), capture_output=True, timeout=60)
    warm = pool.try_run(args, cwd=tmp_path, env=_env(), timeout_sec=30)
    assert warm is not None
    assert warm.returncode == cold.returncode == 1
    assert warm.stderr.splitlines()[-1] == cold.stderr.splitlines()[-1]
    assert b"_run_child" not in warm.stderr


@pytest.mark.parametrize("problem", ["hello_world", "bin_packing", "sorting", "circle_packing"])
def test_warm_evaluation_equals_cold_on_bundled_problems(problem):
    from libreevolve.core.evaluator import CascadeEvaluator
    from libreevolve.problems.loader import load_problem

    problem_dir = EXAMPLES / problem
    loaded = load_problem(problem_dir)
    code = (problem_dir / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    cold = CascadeEvaluator(loaded).evaluate(code, None)
    with WarmEvaluatorPool({"workers": 1}) as warm_pool:
        evaluator = CascadeEvaluator(loaded, warm_worker_pool=warm_pool)
        warm_results = [evaluator.evaluate(code, None) for _ in range(2)]
        report = warm_pool.report()
    for warm in warm_results:
        assert warm.fitness == pytest.approx(cold.fitness, rel=0, abs=1e-12)
        assert warm.is_valid == cold.is_valid
        assert warm.error == cold.error
        assert sorted(warm.metrics) == sorted(cold.metrics)
        for key, value in cold.metrics.items():
            assert warm.metrics[key] == pytest.approx(value, rel=0, abs=1e-12)
        assert [(s.name, s.passed) for s in warm.stages] == [
            (s.name, s.passed) for s in cold.stages]
    # Every validator launch was dispatched warm, once each.
    assert report["warm_pool"]["declined_launches"] == 0
    assert report["physical_dispatches"] == report["completed"] >= 2
    assert report["uncertain_evaluations_charged"] == 0
    validate_worker_pool_report(report)


def test_default_evaluator_has_no_warm_pool():
    from libreevolve.core.evaluator import CascadeEvaluator
    from libreevolve.problems.loader import load_problem

    evaluator = CascadeEvaluator(load_problem(EXAMPLES / "hello_world"))
    assert evaluator._warm_worker_pool is None
    with pytest.raises(TypeError):
        CascadeEvaluator(load_problem(EXAMPLES / "hello_world"), warm_worker_pool=object())


# ---------------------------------------------------------------- isolation

MUTATOR = """
import builtins, json, os, random, sys, subprocess, tempfile
json.LIBREEVOLVE_LEAK = 1
builtins.LIBREEVOLVE_LEAK = 1
sys.modules["libreevolve_leak"] = type(sys)("libreevolve_leak")
sys.path.insert(0, "/libreevolve-leak")
os.environ["LIBREEVOLVE_LEAK"] = "1"
os.chdir(sys.argv[1])
tempfile.tempdir = sys.argv[1]
random.seed(1234)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open(os.path.join(sys.argv[1], "orphan.pid"), "w") as handle:
    handle.write(str(child.pid))
print("mutated")
"""

OBSERVER = """
import builtins, json, os, random, sys, tempfile
print(json.dumps({
    "json_attr": hasattr(json, "LIBREEVOLVE_LEAK"),
    "builtin_attr": hasattr(builtins, "LIBREEVOLVE_LEAK"),
    "module": "libreevolve_leak" in sys.modules,
    "path": "/libreevolve-leak" in sys.path,
    "env": os.environ.get("LIBREEVOLVE_LEAK"),
    "cwd": os.getcwd(),
    "tempdir": tempfile.tempdir,
    "gettempdir": tempfile.gettempdir(),
    "random": random.random(),
}))
"""


def test_candidate_global_state_does_not_leak_into_next_candidate(pool, tmp_path):
    import random

    mutator = _script(tmp_path, "mutator.py", MUTATOR)
    observer = _script(tmp_path, "observer.py", OBSERVER)
    scratch = tmp_path / "scratch"
    clean = tmp_path / "clean"
    scratch.mkdir()
    clean.mkdir()
    first = pool.try_run([sys.executable, str(mutator), str(scratch)],
                         cwd=tmp_path, env=_env(TMPDIR=str(tmp_path)), timeout_sec=30)
    assert first is not None and first.returncode == 0, first.stderr
    orphan = int((scratch / "orphan.pid").read_text())
    # The background process left in the candidate's session is killed.
    assert _wait_for(lambda: _pid_gone(orphan))
    observed = []
    for _ in range(2):
        result = pool.try_run([sys.executable, str(observer)], cwd=clean,
                              env=_env(TMPDIR=str(clean)), timeout_sec=30)
        assert result is not None and result.returncode == 0, result.stderr
        observed.append(json.loads(result.stdout))
    random.seed(1234)
    seeded_value = random.random()
    for view in observed:
        assert view["json_attr"] is False
        assert view["builtin_attr"] is False
        assert view["module"] is False
        assert view["path"] is False
        assert view["env"] is None
        assert os.path.realpath(view["cwd"]) == os.path.realpath(clean)
        assert view["tempdir"] is None
        assert os.path.realpath(view["gettempdir"]) == os.path.realpath(clean)
        assert view["random"] != seeded_value
    # Each child draws fresh global random state, like a fresh interpreter.
    assert observed[0]["random"] != observed[1]["random"]
    assert pool.report()["warm_pool"]["zygotes_started"] == 1


def test_child_cannot_reach_protocol_descriptors(pool, tmp_path):
    script = _script(tmp_path, "fds.py", """
        import json, os, stat
        open_fds = []
        for fd in range(3, 256):
            try:
                info = os.fstat(fd)
            except OSError:
                continue
            entropy = (
                stat.S_ISCHR(info.st_mode)
                and not os.get_inheritable(fd)
                and os.path.samestat(info, os.stat("/dev/urandom"))
            )
            open_fds.append("urandom" if entropy else fd)
        print(json.dumps(open_fds))
    """)
    result = pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                          timeout_sec=30)
    assert result is not None and result.returncode == 0
    # Some Python builds retain a private /dev/urandom handle when the
    # worker imports random. Require independent cold-start evidence for it.
    observed = json.loads(result.stdout)
    assert observed in ([], ["urandom"])
    if observed:
        startup = "import random\nrandom.seed()\n"
        cold = subprocess.check_output(
            [sys.executable, "-c", startup + script.read_text(encoding="utf-8")],
            cwd=tmp_path, env=_env(), close_fds=True, timeout=30,
        )
        assert json.loads(cold) == observed


def test_hash_seed_change_uses_a_matching_zygote(pool, tmp_path):
    script = _script(tmp_path, "h.py", "print(hash('libreevolve'))\n")
    args = [sys.executable, str(script)]
    for seed in ("1", "2", "1"):
        env = _env(PYTHONHASHSEED=seed)
        cold = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, timeout=60)
        warm = pool.try_run(args, cwd=tmp_path, env=env, timeout_sec=30)
        assert warm is not None and warm.stdout == cold.stdout
    report = pool.report()["warm_pool"]
    assert report["zygotes_started"] == 3
    assert report["zygotes_recycled"] == 2


# ------------------------------------------------- recovery and accounting

SLEEPER = """
import os, sys, time
with open(sys.argv[1], "w") as handle:
    handle.write(f"{os.getpid()} {os.getppid()}")
time.sleep(60)
"""


def _start_sleeper(pool, tmp_path, marker):
    script = _script(tmp_path, "sleeper.py", SLEEPER)
    box: dict = {}

    def run():
        box["result"] = pool.try_run([sys.executable, str(script), str(marker)],
                                     cwd=tmp_path, env=_env(), timeout_sec=120)

    thread = threading.Thread(target=run)
    thread.start()
    assert _wait_for(lambda: marker.exists() and marker.read_text().count(" ") == 1)
    child_pid, zygote_pid = (int(x) for x in marker.read_text().split())
    return thread, box, child_pid, zygote_pid


def test_zygote_crash_mid_evaluation_is_recovered_exactly_once(pool, tmp_path):
    marker = tmp_path / "marker"
    thread, box, child_pid, zygote_pid = _start_sleeper(pool, tmp_path, marker)
    os.kill(zygote_pid, signal.SIGKILL)
    thread.join(30)
    assert not thread.is_alive()
    result = box["result"]
    assert result is not None
    assert result.recovery == "zygote_died"
    assert result.returncode is None
    assert _wait_for(lambda: _pid_gone(child_pid))
    report = pool.report()
    assert report["recoveries"] == {"lease_expired": 0, "worker_dead": 1}
    assert report["uncertain_evaluations_charged"] == 1
    assert report["physical_dispatches"] == 1
    assert report["lost"] == 1 and report["completed"] == 0
    validate_worker_pool_report(report)
    # The recovered evaluation is not re-run; the next one gets a new zygote.
    script = _script(tmp_path, "ok.py", "print('ok')\n")
    follow = pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                          timeout_sec=30)
    assert follow is not None and follow.stdout == b"ok\n"
    report = pool.report()
    assert report["physical_dispatches"] == 2
    assert report["completed"] == 1
    assert report["uncertain_evaluations_charged"] == 1
    assert report["warm_pool"]["zygotes_started"] == 2
    validate_worker_pool_report(report)


def test_hung_zygote_lease_expires_and_is_recovered_exactly_once(tmp_path):
    config = {"workers": 1, "heartbeat_interval_seconds": 0.1, "lease_ttl_seconds": 0.6}
    with WarmEvaluatorPool(config) as pool:
        marker = tmp_path / "marker"
        thread, box, child_pid, zygote_pid = _start_sleeper(pool, tmp_path, marker)
        os.kill(zygote_pid, signal.SIGSTOP)
        try:
            thread.join(30)
        finally:
            try:
                os.kill(zygote_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        assert not thread.is_alive()
        result = box["result"]
        assert result is not None and result.recovery == "lease_expired"
        assert _wait_for(lambda: _pid_gone(child_pid))
        assert _wait_for(lambda: _pid_gone(zygote_pid))
        report = pool.report()
        assert report["recoveries"] == {"lease_expired": 1, "worker_dead": 0}
        assert report["uncertain_evaluations_charged"] == 1
        assert report["physical_dispatches"] == 1
        validate_worker_pool_report(report)
        script = _script(tmp_path, "ok.py", "print('ok')\n")
        follow = pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                              timeout_sec=30)
        assert follow is not None and follow.stdout == b"ok\n"
        report = pool.report()
        assert report["recoveries"] == {"lease_expired": 1, "worker_dead": 0}
        validate_worker_pool_report(report)


def test_candidate_timeout_kills_session_like_cold_path(pool, tmp_path):
    script = _script(tmp_path, "spin.py", """
        import subprocess, sys
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print("spinning", flush=True)
        while True:
            pass
    """)
    result = pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                          timeout_sec=1.0)
    assert result is not None
    assert result.timed_out is True
    assert result.returncode == -signal.SIGKILL
    assert result.stdout == b"spinning\n"
    assert result.cleanup["method"] == "warm_zygote_killpg"
    report = pool.report()
    # A timeout is a completed evaluation, not a recovery, exactly as cold.
    assert report["completed"] == 1 and report["uncertain_evaluations_charged"] == 0
    validate_worker_pool_report(report)
    follow = pool.try_run([sys.executable, str(_script(tmp_path, "ok.py", "print(2)\n"))],
                          cwd=tmp_path, env=_env(), timeout_sec=30)
    assert follow is not None and follow.stdout == b"2\n"


def test_rlimits_from_the_launch_wrapper_apply_in_the_warm_child(pool, tmp_path):
    script = _script(tmp_path, "limits.py", """
        import resource
        print(resource.getrlimit(resource.RLIMIT_CPU)[0])
    """)
    args = posix_rlimit_launch_args([sys.executable, str(script)], cpu_time_sec=7,
                                    memory_bytes=None, python_executable=sys.executable)
    cold = subprocess.run(args, cwd=tmp_path, env=_env(), capture_output=True, timeout=60)
    warm = pool.try_run(args, cwd=tmp_path, env=_env(), timeout_sec=30)
    assert warm is not None
    assert warm.stdout == cold.stdout == b"7\n"


def test_dispatch_cap_is_never_exceeded(tmp_path):
    script = _script(tmp_path, "ok.py", "print('ok')\n")
    args = [sys.executable, str(script)]
    with WarmEvaluatorPool({"workers": 1, "max_dispatches": 2}) as pool:
        outcomes = [pool.try_run(args, cwd=tmp_path, env=_env(), timeout_sec=30)
                    for _ in range(3)]
        report = pool.report()
    assert [o is not None for o in outcomes] == [True, True, False]
    assert report["physical_dispatches"] == 2 <= report["max_dispatches"]
    assert report["warm_pool"]["declined_launches"] == 1
    validate_worker_pool_report(report)


def test_evaluator_falls_back_cold_when_pool_declines():
    from libreevolve.core.evaluator import CascadeEvaluator
    from libreevolve.problems.loader import load_problem

    problem_dir = EXAMPLES / "hello_world"
    code = (problem_dir / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    loaded = load_problem(problem_dir)
    cold = CascadeEvaluator(loaded).evaluate(code, None)
    with WarmEvaluatorPool({"workers": 1, "max_dispatches": 1}) as pool:
        evaluator = CascadeEvaluator(loaded, warm_worker_pool=pool)
        results = [evaluator.evaluate(code, None) for _ in range(2)]
        report = pool.report()
    assert report["physical_dispatches"] == 1
    assert report["warm_pool"]["declined_launches"] >= 1
    assert all(r.fitness == cold.fitness and r.is_valid == cold.is_valid for r in results)


def test_recycles_after_max_tasks_per_worker(tmp_path):
    script = _script(tmp_path, "ok.py", "print('ok')\n")
    with WarmEvaluatorPool({"workers": 1, "max_tasks_per_worker": 2}) as pool:
        for _ in range(5):
            assert pool.try_run([sys.executable, str(script)], cwd=tmp_path,
                                env=_env(), timeout_sec=30) is not None
        report = pool.report()["warm_pool"]
    assert report["zygotes_started"] == 3
    assert report["zygotes_recycled"] == 2


def test_concurrent_callers_share_the_pool(tmp_path):
    script = _script(tmp_path, "echo.py", "import sys; print(sys.argv[1])\n")
    results: dict[int, bytes] = {}

    def run(index: int) -> None:
        outcome = pool.try_run([sys.executable, str(script), str(index)], cwd=tmp_path,
                               env=_env(), timeout_sec=60)
        assert outcome is not None
        results[index] = outcome.stdout

    with WarmEvaluatorPool({"workers": 2}) as pool:
        threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        report = pool.report()
    assert results == {i: f"{i}\n".encode() for i in range(6)}
    assert report["physical_dispatches"] == report["completed"] == 6
    assert report["warm_pool"]["zygotes_started"] == 2
    validate_worker_pool_report(report)


def test_close_stops_zygotes(tmp_path):
    pool = WarmEvaluatorPool({"workers": 1})
    script = _script(tmp_path, "ok.py", "print('ok')\n")
    assert pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                        timeout_sec=30) is not None
    pids = pool.zygote_pids()
    assert len(pids) == 1
    pool.close()
    assert _wait_for(lambda: _pid_gone(pids[0]))
    assert pool.try_run([sys.executable, str(script)], cwd=tmp_path, env=_env(),
                        timeout_sec=30) is None


# ---------------------------------------------------------------- benchmark


def test_cold_start_savings_benchmark(tmp_path, record_property):
    """Measure 20 fast launches cold vs warm. Reported, never asserted on time."""
    script = _script(tmp_path, "fast.py", """
        import json, math, inspect, importlib.util
        print(json.dumps({"value": math.sqrt(4.0)}))
    """)
    args = [sys.executable, str(script)]
    runs = 20
    started = time.perf_counter()
    for _ in range(runs):
        completed = subprocess.run(args, cwd=tmp_path, env=_env(), capture_output=True,
                                   timeout=60, start_new_session=True)
        assert completed.returncode == 0
    cold_seconds = time.perf_counter() - started
    with WarmEvaluatorPool({"workers": 1}) as pool:
        assert pool.try_run(args, cwd=tmp_path, env=_env(), timeout_sec=30) is not None
        started = time.perf_counter()
        for _ in range(runs):
            outcome = pool.try_run(args, cwd=tmp_path, env=_env(), timeout_sec=30)
            assert outcome is not None and outcome.returncode == 0
        warm_seconds = time.perf_counter() - started
    record_property("warm_pool_cold_seconds", cold_seconds)
    record_property("warm_pool_warm_seconds", warm_seconds)
    print(f"\nwarm pool benchmark: {runs} launches cold={cold_seconds:.3f}s "
          f"warm={warm_seconds:.3f}s speedup={cold_seconds / warm_seconds:.2f}x")
