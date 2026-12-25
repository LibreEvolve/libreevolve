"""Offline tests for the Rust candidate runner (#369).

No test here fetches crates, calls a model or needs network access.  The only
test that launches a real toolchain is skipped when ``rustc`` is absent.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from libreevolve.core.candidate_runner import FAILURE_REASONS, ProcessOutcome
from libreevolve.runners import RUNNERS, get_runner
from libreevolve.runners.rust import (
    CARGO_HOME_SHARED_CACHE,
    FAILURE_REASON_BY_STATUS,
    MODE_CARGO_BENCH,
    MODE_CARGO_TEST,
    MODE_RUSTC,
    RustDiagnostic,
    RustDiagnostics,
    RustLayout,
    RustRunner,
    RustRunnerConfigError,
    RustRunnerOptions,
    RustRunStatus,
    build_cargo_build_command,
    build_cargo_run_command,
    build_clippy_command,
    build_rust_env,
    build_rustc_command,
    format_rust_feedback,
    parse_bench_ns,
    parse_rust_diagnostics,
    parse_test_counts,
    timing_score,
)


FIXTURE_LINES = [
    # Bare rustc --error-format=json diagnostic (E0308) with a primary span.
    {
        "$message_type": "diagnostic",
        "message": "mismatched types",
        "code": {"code": "E0308", "explanation": "long text"},
        "level": "error",
        "spans": [
            {"file_name": "main.rs", "line_start": 7, "column_start": 3, "is_primary": False},
            {"file_name": "main.rs", "line_start": 4, "column_start": 18, "is_primary": True},
        ],
        "children": [],
        "rendered": "error[E0308]: mismatched types\n --> main.rs:4:18\n",
    },
    # Summary noise that must not become feedback.
    {"$message_type": "diagnostic", "message": "aborting due to 1 previous error", "code": None, "level": "error", "spans": [], "children": []},
    {"$message_type": "diagnostic", "message": "1 warning emitted", "code": None, "level": "warning", "spans": [], "children": []},
    {"$message_type": "diagnostic", "message": "some note", "code": None, "level": "note", "spans": [], "children": []},
]


def _cargo_message(message: dict) -> dict:
    return {
        "reason": "compiler-message",
        "package_id": "path+file:///ws#candidate@0.1.0",
        "manifest_path": "/ws/Cargo.toml",
        "target": {"kind": ["lib"], "name": "candidate"},
        "message": message,
    }


def _layout(tmp_path: Path, options: RustRunnerOptions | None = None) -> RustLayout:
    return RustLayout.under(tmp_path / "scratch dir", options or RustRunnerOptions())


class FakeClock:
    def __init__(self, step_ns: int = 1_000) -> None:
        self.now = 0
        self.step_ns = step_ns

    def __call__(self) -> int:
        self.now += self.step_ns
        return self.now


class FakeProcessRunner:
    """Scripted process runner: pops one outcome per launch and records it."""

    def __init__(self, outcomes: list[ProcessOutcome], *, create_binary: bool = True) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[list[str], Path, float, dict[str, str]]] = []
        self.create_binary = create_binary

    def __call__(self, argv: list[str], cwd: Path, timeout: float, env: dict[str, str]) -> ProcessOutcome:
        self.calls.append((list(argv), cwd, timeout, dict(env)))
        outcome = self.outcomes.pop(0)
        if self.create_binary and "-o" in argv and outcome.returncode == 0:
            Path(argv[argv.index("-o") + 1]).write_bytes(b"binary")
        return outcome


def _which_all(name: str, path: str | None = None) -> str | None:
    if not path:
        return None
    return f"/toolchain/bin/{name}"


def _workspace(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "candidate ws"
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def _runner(options: RustRunnerOptions, fake: FakeProcessRunner, tmp_path: Path, **kwargs) -> RustRunner:
    return RustRunner(
        options,
        process_runner=fake,
        which=kwargs.pop("which", _which_all),
        clock_ns=kwargs.pop("clock_ns", FakeClock()),
        host_env=kwargs.pop("host_env", {"PATH": "/toolchain/bin", "OPENAI_API_KEY": "sk-should-not-leak"}),
        scratch_parent=tmp_path,
        windows=kwargs.pop("windows", False),
        home_dir=kwargs.pop("home_dir", str(tmp_path / "no-home")),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Registration and options
# ---------------------------------------------------------------------------


def test_rust_runner_is_registered():
    assert RUNNERS["rust"] is RustRunner
    assert get_runner("rust") is RustRunner
    with pytest.raises(KeyError, match="no runner registered"):
        get_runner("cobol")


def test_failure_reasons_map_onto_candidate_runner_reasons():
    for status in RustRunStatus:
        reason = FAILURE_REASON_BY_STATUS[status]
        if status is RustRunStatus.OK:
            assert reason is None
        else:
            assert reason in FAILURE_REASONS


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "make"},
        {"source_file": "../escape.rs"},
        {"source_file": "/abs/main.rs"},
        {"edition": "2099"},
        {"opt_level": "9"},
        {"build_timeout_sec": 0},
        {"run_timeout_sec": float("nan")},
        {"benchmark_repeats": 0},
        {"cargo_home_mode": CARGO_HOME_SHARED_CACHE},
        {"cargo_home_mode": CARGO_HOME_SHARED_CACHE, "shared_cargo_home": "relative"},
        {"shared_cargo_home": "/abs"},
        {"run_args": ("ok", "bad\x00")},
        {"extra_env_passthrough": ("BAD-NAME",)},
    ],
)
def test_invalid_options_are_rejected(kwargs):
    with pytest.raises(RustRunnerConfigError):
        RustRunnerOptions(**kwargs)


# ---------------------------------------------------------------------------
# Command and environment construction
# ---------------------------------------------------------------------------


def test_rustc_command_is_exact(tmp_path):
    options = RustRunnerOptions(edition="2021", opt_level="2", source_file="src/main.rs")
    layout = _layout(tmp_path, options)
    argv = build_rustc_command("/tc/rustc", layout, options, windows=False)
    assert argv == [
        "/tc/rustc",
        "--edition",
        "2021",
        "--crate-type",
        "bin",
        "--crate-name",
        "candidate",
        "-C",
        "opt-level=2",
        "--error-format=json",
        "-o",
        str(layout.target_dir / "candidate"),
        "src/main.rs",
    ]


def test_rustc_command_uses_exe_suffix_on_windows(tmp_path):
    layout = _layout(tmp_path)
    argv = build_rustc_command(r"C:\Program Files\Rust\rustc.exe", layout, RustRunnerOptions(), windows=True)
    out = argv[argv.index("-o") + 1]
    assert out.endswith("candidate.exe")
    # Paths with spaces stay single argv elements; no shell quoting is involved.
    assert argv[0] == r"C:\Program Files\Rust\rustc.exe"
    assert " " in out


def test_cargo_test_commands_are_offline_with_isolated_target_dir(tmp_path):
    options = RustRunnerOptions(mode=MODE_CARGO_TEST, run_args=("--test-threads", "1"))
    layout = _layout(tmp_path, options)
    build = build_cargo_build_command("cargo", layout, options)
    run = build_cargo_run_command("cargo", layout, options)
    assert build == [
        "cargo",
        "test",
        "--offline",
        "--no-run",
        "--message-format=json",
        "--manifest-path",
        str(layout.workspace / "Cargo.toml"),
        "--target-dir",
        str(layout.target_dir),
        "--release",
    ]
    assert run == [
        "cargo",
        "test",
        "--offline",
        "--manifest-path",
        str(layout.workspace / "Cargo.toml"),
        "--target-dir",
        str(layout.target_dir),
        "--release",
        "--",
        "--test-threads",
        "1",
    ]


def test_cargo_bench_and_clippy_commands(tmp_path):
    options = RustRunnerOptions(mode=MODE_CARGO_BENCH)
    layout = _layout(tmp_path, options)
    build = build_cargo_build_command("cargo", layout, options)
    assert build[:5] == ["cargo", "bench", "--offline", "--no-run", "--message-format=json"]
    assert "--release" not in build  # cargo bench always uses the bench profile
    clippy = build_clippy_command("cargo", layout, options)
    assert clippy[:5] == ["cargo", "clippy", "--offline", "--all-targets", "--message-format=json"]
    for argv in (build, build_cargo_run_command("cargo", layout, options), clippy):
        assert "--offline" in argv
        assert argv[argv.index("--target-dir") + 1] == str(layout.target_dir)


def test_env_is_minimal_offline_and_isolated(tmp_path):
    layout = _layout(tmp_path)
    rustup = tmp_path / "realhome" / ".rustup"
    rustup.mkdir(parents=True)
    host = {
        "PATH": "/usr/bin",
        "TMPDIR": "/tmp/x",
        "HOME": "/home/real",
        "OPENAI_API_KEY": "sk-secret",  # pragma: allowlist secret
        "CARGO_HOME": "/home/real/.cargo",
        "CARGO_TARGET_DIR": "/shared/target",
        "RUSTFLAGS": "-C link-arg=evil",
        "RUSTC_WRAPPER": "sccache",
    }
    env = build_rust_env(layout, RustRunnerOptions(), host_env=host, windows=False, home_dir=str(tmp_path / "realhome"))
    assert env == {
        "PATH": "/usr/bin",
        "TMPDIR": "/tmp/x",
        "RUSTUP_HOME": str(rustup),
        "HOME": str(layout.home),
        "CARGO_HOME": str(layout.cargo_home),
        "CARGO_TARGET_DIR": str(layout.target_dir),
        "CARGO_NET_OFFLINE": "true",
        "CARGO_TERM_COLOR": "never",
        "CARGO_INCREMENTAL": "0",
        "RUSTUP_AUTO_INSTALL": "0",
        "RUST_BACKTRACE": "0",
        "LC_ALL": "C",
    }
    assert layout.cargo_home == layout.scratch / "cargo-home"
    assert layout.target_dir == layout.scratch / "target"


def test_env_windows_passthrough_is_case_insensitive(tmp_path):
    layout = _layout(tmp_path)
    host = {"Path": r"C:\Windows;C:\rust\bin", "SystemRoot": r"C:\Windows", "RUSTUP_HOME": r"C:\r", "AWS_SECRET": "x"}
    env = build_rust_env(layout, RustRunnerOptions(), host_env=host, windows=True, home_dir=str(tmp_path))
    assert env["PATH"] == r"C:\Windows;C:\rust\bin"
    assert env["SYSTEMROOT"] == r"C:\Windows"
    assert env["RUSTUP_HOME"] == r"C:\r"
    assert env["USERPROFILE"] == str(layout.home)
    assert "AWS_SECRET" not in env


def test_shared_cache_cargo_home(tmp_path):
    shared = str(tmp_path / "cache")
    options = RustRunnerOptions(mode=MODE_CARGO_TEST, cargo_home_mode=CARGO_HOME_SHARED_CACHE, shared_cargo_home=shared)
    layout = _layout(tmp_path, options)
    env = build_rust_env(layout, options, host_env={}, windows=False, home_dir=str(tmp_path))
    assert env["CARGO_HOME"] == shared
    assert env["CARGO_NET_OFFLINE"] == "true"


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def test_parse_rustc_json_lines():
    text = "\n".join(json.dumps(line) for line in FIXTURE_LINES)
    diagnostics = parse_rust_diagnostics(text)
    assert diagnostics.items == (
        RustDiagnostic(level="error", message="mismatched types", code="E0308", file="main.rs", line=4, column=18),
    )
    assert diagnostics.total == 1
    assert diagnostics.error_count == 1


def test_parse_cargo_messages_with_crlf_non_utf8_and_noise():
    warning = {
        "message": "unused variable: `x`",
        "code": {"code": "unused_variables", "explanation": None},
        "level": "warning",
        "spans": [{"file_name": "src/lib.rs", "line_start": 2, "column_start": 9, "is_primary": True}],
    }
    clippy = {
        "message": "this `if` has identical blocks",
        "code": {"code": "clippy::if_same_then_else", "explanation": None},
        "level": "warning",
        "spans": [{"file_name": "/abs/ws/src/lib.rs", "line_start": 5, "column_start": 1, "is_primary": True}],
    }
    error = dict(FIXTURE_LINES[0])
    error["message"] = "mismatched types caf\ufffd"
    lines = [
        b"   Compiling candidate v0.1.0 (/abs/ws)",
        json.dumps(_cargo_message(warning)).encode(),
        json.dumps(_cargo_message(clippy)).encode(),
        # Invalid UTF-8 inside a JSON string value.
        json.dumps(_cargo_message(FIXTURE_LINES[0])).replace("mismatched types", "mismatched types caf\xff").encode("latin-1"),
        json.dumps(_cargo_message(warning)).encode(),  # duplicate (lib + test target)
        b'{"reason":"compiler-artifact","target":{}}',
        b'{"reason":"build-finished","success":false}',
        b"{not json",
        b"[1, 2]",
    ]
    data = b"\r\n".join(lines) + b"\r\n"
    diagnostics = parse_rust_diagnostics(data, roots=("/abs/ws",))
    assert [item.level for item in diagnostics.items] == ["error", "warning", "warning"]
    first = diagnostics.items[0]
    assert first.code == "E0308"
    assert first.message.startswith("mismatched types caf")
    assert "\r" not in first.message
    assert diagnostics.items[1].location == "src/lib.rs:2:9"
    assert diagnostics.items[2].code == "clippy::if_same_then_else"
    assert diagnostics.items[2].file == "src/lib.rs"


def test_external_absolute_paths_are_not_surfaced():
    message = {
        "message": "error in dependency",
        "level": "error",
        "code": None,
        "spans": [{"file_name": "/home/someone/.cargo/registry/src/x/lib.rs", "line_start": 1, "column_start": 1, "is_primary": True}],
    }
    diagnostics = parse_rust_diagnostics(json.dumps(message), roots=("/ws",))
    assert diagnostics.items[0].file == "<external>/lib.rs"
    windows = dict(message, spans=[{"file_name": r"C:\Users\someone\x\lib.rs", "line_start": 1, "column_start": 2, "is_primary": True}])
    assert parse_rust_diagnostics(json.dumps(windows)).items[0].file == "<external>/lib.rs"


def test_messages_are_trimmed_and_redacted():
    message = {
        "message": "token=abc123secretvalue in " + "x" * 1000 + "\nsecond line",
        "level": "error",
        "code": None,
        "spans": [],
    }
    item = parse_rust_diagnostics(json.dumps(message), max_message_chars=60).items[0]
    assert "abc123secretvalue" not in item.message
    assert "[REDACTED]" in item.message
    assert "second line" not in item.message
    assert len(item.message) <= 60
    assert item.message.endswith("...")


def test_feedback_truncation_counts_and_order():
    items = tuple(
        RustDiagnostic(level="error", message=f"problem {i}", code="E0001", file="main.rs", line=i, column=1)
        for i in range(10)
    ) + (RustDiagnostic(level="warning", message="unused", file="main.rs", line=99, column=1),)
    feedback = format_rust_feedback(RustDiagnostics(items), max_items=3, max_chars=4000)
    lines = feedback.splitlines()
    assert lines[0] == "rustc: 10 errors, 1 warning (showing 3 of 11)"
    assert lines[1] == "error[E0001] main.rs:0:1: problem 0"
    assert lines[3] == "error[E0001] main.rs:2:1: problem 2"
    assert lines[-1] == "... 8 more diagnostics omitted"
    tight = format_rust_feedback(RustDiagnostics(items), max_items=10, max_chars=120)
    assert len(tight) <= 120
    assert tight.splitlines()[-1].startswith("... ")
    assert format_rust_feedback(RustDiagnostics()) == ""


def test_test_counts_and_bench_parsing():
    output = (
        "running 2 tests\r\ntest a ... ok\r\ntest b ... FAILED\r\n"
        "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\r\n"
        "test result: ok. 3 passed; 0 failed; 2 ignored; 0 measured\r\n"
    )
    counts = parse_test_counts(output)
    assert (counts.passed, counts.failed, counts.ignored, counts.result_lines) == (4, 1, 2, 2)
    bench = parse_bench_ns(
        b"test bench_sort   ... bench:       1,234 ns/iter (+/- 56)\n"
        b"test bench_fast   ... bench:          12.50 ns/iter (+/- 1)\n"
        b"test not_a_bench ... ok\n"
    )
    assert bench == {"bench_sort": 1234, "bench_fast": 12}
    assert all(isinstance(value, int) for value in bench.values())


def test_timing_score_is_positive_and_monotonic():
    assert timing_score(1_000_000_000) == pytest.approx(1.0)
    assert timing_score(500) > timing_score(1_000)
    assert timing_score(0) == pytest.approx(1e9)


# ---------------------------------------------------------------------------
# Runner behaviour with a fake process runner
# ---------------------------------------------------------------------------


def test_rustc_round_trip_with_fake_runner(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n", "nested/data.txt": "x"})
    if hasattr(os, "symlink"):
        try:
            os.symlink(tmp_path / "outside", workspace / "link")
        except OSError:
            pass
    fake = FakeProcessRunner(
        [ProcessOutcome(0, "", "")]
        + [ProcessOutcome(0, "42\n", "") for _ in range(3)]
    )
    clock = FakeClock(step_ns=1_000)
    options = RustRunnerOptions(benchmark_repeats=3, run_cpu_time_sec=None)
    result = _runner(options, fake, tmp_path, clock_ns=clock).run(workspace)
    assert result.status is RustRunStatus.OK
    assert result.timing is not None
    assert result.timing.samples_ns == (1_000, 1_000, 1_000)
    assert result.timing.median_ns == 1_000
    assert result.score == pytest.approx(1e6)
    assert result.stdout == "42\n"
    build_argv, build_cwd, build_timeout, build_env = fake.calls[0]
    assert build_argv[0] == "/toolchain/bin/rustc"
    assert build_cwd.name == "workspace"
    assert build_timeout == pytest.approx(options.build_timeout_sec)
    assert "OPENAI_API_KEY" not in build_env
    assert build_env["CARGO_NET_OFFLINE"] == "true"
    # Recorded commands use basenames and placeholders, never scratch paths.
    record = result.to_dict()
    assert record["commands"][0]["argv"][0] == "rustc"
    assert any(
        arg.startswith("{target_dir}") and arg.endswith("candidate")
        for arg in record["commands"][0]["argv"]
    )
    assert str(tmp_path) not in json.dumps(record)
    assert not list(tmp_path.glob("libreevolve-rust-*")), "scratch dir must be removed"
    stage = result.to_stage_result("rust_bench")
    assert stage.passed and stage.error is None
    assert stage.metrics["rust_median_ns"] == 1_000
    assert stage.metadata["rust_runner"]["status"] == "ok"


def test_copied_workspace_skips_links_and_target(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n", "target/stale": "x"})
    seen: dict[str, list[str]] = {}

    def runner(argv, cwd, timeout, env):
        seen["files"] = sorted(p.relative_to(cwd).as_posix() for p in Path(cwd).rglob("*") if p.is_file())
        return ProcessOutcome(1, "", "")

    RustRunner(RustRunnerOptions(), process_runner=runner, which=_which_all, host_env={"PATH": "/x"},
               scratch_parent=tmp_path, windows=False, home_dir=str(tmp_path)).run(workspace)
    assert seen["files"] == ["main.rs"]


def test_run_step_is_wrapped_with_rlimits_on_posix(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n"})
    fake = FakeProcessRunner([ProcessOutcome(0, "", ""), ProcessOutcome(0, "", "")])
    options = RustRunnerOptions(benchmark_repeats=1, run_cpu_time_sec=5)
    _runner(options, fake, tmp_path).run(workspace)
    build_argv = fake.calls[0][0]
    run_argv = fake.calls[1][0]
    assert build_argv[0].endswith("rustc")  # the build is never wrapped
    assert run_argv[0] == sys.executable
    assert run_argv[1] == "-c"
    assert "RLIMIT_CORE" in run_argv[2]
    assert json.loads(run_argv[3]) == {"RLIMIT_CPU": 5}
    assert run_argv[4].endswith("candidate")


def test_build_failure_yields_diagnostic_feedback(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() { let x: i32 = \"a\"; }\n"})
    stderr = "\r\n".join(json.dumps(line) for line in FIXTURE_LINES)
    fake = FakeProcessRunner([ProcessOutcome(1, "", stderr)])
    result = _runner(RustRunnerOptions(), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.BUILD_FAILED
    assert result.failure_reason == "candidate_runner_build_failed"
    assert result.feedback.splitlines() == [
        "rustc: 1 error, 0 warnings (showing 1 of 1)",
        "error[E0308] main.rs:4:18: mismatched types",
    ]
    assert len(fake.calls) == 1
    stage = result.to_stage_result()
    assert not stage.passed
    assert stage.score is None
    assert stage.error == "candidate_runner_build_failed"
    assert "E0308" in stage.stderr


def test_build_timeout_with_fake_runner(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n"})
    fake = FakeProcessRunner([ProcessOutcome(None, "", "", timed_out=True)])
    result = _runner(RustRunnerOptions(build_timeout_sec=2.5), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.BUILD_TIMEOUT
    assert result.failure_reason == "candidate_build_timeout"
    assert fake.calls[0][2] == pytest.approx(2.5)


def test_run_timeout_with_fake_runner(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() { loop {} }\n"})
    fake = FakeProcessRunner([ProcessOutcome(0, "", ""), ProcessOutcome(None, "partial", "", timed_out=True)])
    result = _runner(RustRunnerOptions(run_timeout_sec=1.5, benchmark_repeats=3), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.RUN_TIMEOUT
    assert result.failure_reason == "candidate_runner_timeout"
    assert result.score is None
    assert len(fake.calls) == 2
    assert fake.calls[1][2] == pytest.approx(1.5)


def test_run_failure_and_spawn_error(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() { panic!() }\n"})
    fake = FakeProcessRunner([ProcessOutcome(0, "", ""), ProcessOutcome(101, "", "thread 'main' panicked")])
    result = _runner(RustRunnerOptions(), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.RUN_FAILED
    assert "panicked" in result.feedback
    spawn = FakeProcessRunner([ProcessOutcome(None, "", "", spawn_error="FileNotFoundError: gone")])
    result = _runner(RustRunnerOptions(), spawn, tmp_path).run(workspace)
    assert result.status is RustRunStatus.SPAWN_ERROR
    assert result.failure_reason == "candidate_runner_spawn_error"


def test_command_policy_blocks_before_launch(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n"})
    fake = FakeProcessRunner([])
    result = _runner(RustRunnerOptions(), fake, tmp_path, external_command_policy={"mode": "deny"}).run(workspace)
    assert result.status is RustRunStatus.COMMAND_BLOCKED
    assert result.failure_reason == "candidate_runner_command_blocked"
    assert fake.calls == []


def test_cargo_test_flow_and_failure(tmp_path):
    workspace = _workspace(tmp_path, {"Cargo.toml": "[package]\nname='c'\n", "src/lib.rs": ""})
    ok = FakeProcessRunner([
        ProcessOutcome(0, '{"reason":"build-finished","success":true}\n', ""),
        ProcessOutcome(0, "test result: ok. 3 passed; 0 failed; 0 ignored\n", ""),
    ])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST), ok, tmp_path).run(workspace)
    assert result.status is RustRunStatus.OK
    assert result.score == pytest.approx(1.0)
    assert ok.calls[0][0][:4] == ["/toolchain/bin/cargo", "test", "--offline", "--no-run"]
    assert ok.calls[0][3]["CARGO_TARGET_DIR"].endswith("target")

    failing = FakeProcessRunner([
        ProcessOutcome(0, "", ""),
        ProcessOutcome(101, "test result: FAILED. 2 passed; 1 failed; 0 ignored\n", "error: test failed"),
    ])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST), failing, tmp_path).run(workspace)
    assert result.status is RustRunStatus.TEST_FAILED
    assert result.failure_reason == "candidate_runner_run_failed"
    assert result.tests is not None and result.tests.failed == 1
    assert "1 failed" in (result.detail or "")


def test_cargo_build_failure_parses_stdout_json(tmp_path):
    workspace = _workspace(tmp_path, {"Cargo.toml": "", "src/lib.rs": ""})
    stdout = json.dumps(_cargo_message(FIXTURE_LINES[0])) + "\n"
    fake = FakeProcessRunner([ProcessOutcome(101, stdout, "error: could not compile")])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.BUILD_FAILED
    assert result.feedback.startswith("cargo: 1 error")


def test_cargo_bench_scores_integer_ns(tmp_path):
    workspace = _workspace(tmp_path, {"Cargo.toml": "", "benches/b.rs": ""})
    fake = FakeProcessRunner([
        ProcessOutcome(0, "", ""),
        ProcessOutcome(0, "test b1 ... bench: 1,000 ns/iter (+/- 3)\ntest b2 ... bench: 3,000 ns/iter (+/- 3)\n"
                          "test result: ok. 0 passed; 0 failed; 0 ignored; 2 measured\n", ""),
    ])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_BENCH), fake, tmp_path).run(workspace)
    assert result.status is RustRunStatus.OK
    assert result.benchmarks == {"b1": 1000, "b2": 3000}
    assert result.score == pytest.approx(1e9 / 4000)


def test_clippy_warnings_feed_back_and_missing_clippy_is_tolerated(tmp_path):
    workspace = _workspace(tmp_path, {"Cargo.toml": "", "src/lib.rs": ""})
    lint = {
        "message": "needless return",
        "code": {"code": "clippy::needless_return"},
        "level": "warning",
        "spans": [{"file_name": "src/lib.rs", "line_start": 3, "column_start": 5, "is_primary": True}],
    }
    with_clippy = FakeProcessRunner([
        ProcessOutcome(0, json.dumps(_cargo_message(lint)) + "\n", ""),
        ProcessOutcome(0, "", ""),
        ProcessOutcome(0, "test result: ok. 1 passed; 0 failed; 0 ignored\n", ""),
    ])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST, clippy=True), with_clippy, tmp_path).run(workspace)
    assert result.status is RustRunStatus.OK
    assert result.clippy_available is True
    assert "warning[clippy::needless_return] src/lib.rs:3:5: needless return" in result.feedback
    assert with_clippy.calls[0][0][1] == "clippy"

    without = FakeProcessRunner([
        ProcessOutcome(101, "", "error: no such command: `clippy`"),
        ProcessOutcome(0, "", ""),
        ProcessOutcome(0, "test result: ok. 1 passed; 0 failed; 0 ignored\n", ""),
    ])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST, clippy=True), without, tmp_path).run(workspace)
    assert result.status is RustRunStatus.OK
    assert result.clippy_available is False


# ---------------------------------------------------------------------------
# Missing toolchain
# ---------------------------------------------------------------------------


def test_graceful_skip_when_rustc_absent_with_empty_path(tmp_path):
    workspace = _workspace(tmp_path, {"main.rs": "fn main() {}\n"})
    fake = FakeProcessRunner([])
    runner = RustRunner(
        RustRunnerOptions(),
        process_runner=fake,
        host_env={"PATH": ""},
        scratch_parent=tmp_path,
        home_dir=str(tmp_path),
    )
    result = runner.run(workspace)
    assert result.status is RustRunStatus.TOOLCHAIN_UNAVAILABLE
    assert result.skipped
    assert result.failure_reason == "candidate_runner_toolchain_unavailable"
    assert "rustc" in (result.detail or "")
    assert fake.calls == []
    stage = result.to_stage_result()
    assert not stage.passed
    assert stage.metadata["rust_runner"]["skipped"] is True


def test_cargo_mode_reports_missing_cargo(tmp_path):
    workspace = _workspace(tmp_path, {"Cargo.toml": ""})

    def only_rustc(name, path=None):
        return "/tc/rustc" if name == "rustc" else None

    fake = FakeProcessRunner([])
    result = _runner(RustRunnerOptions(mode=MODE_CARGO_TEST), fake, tmp_path, which=only_rustc).run(workspace)
    assert result.status is RustRunStatus.TOOLCHAIN_UNAVAILABLE
    assert result.detail == "missing: cargo"


# ---------------------------------------------------------------------------
# Real toolchain (skipped when rustc is absent)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("rustc") is None, reason="rustc is not installed")
def test_real_rustc_compile_and_run_round_trip(tmp_path):
    workspace = _workspace(
        tmp_path,
        {
            "main.rs": (
                "fn main() {\n"
                "    let total: u64 = (1..=1000u64).sum();\n"
                "    println!(\"{}\", total);\n"
                "}\n"
            )
        },
    )
    options = RustRunnerOptions(mode=MODE_RUSTC, benchmark_repeats=3, opt_level="1", build_timeout_sec=300)
    result = RustRunner(options, scratch_parent=tmp_path).run(workspace)
    assert result.status is RustRunStatus.OK, (result.detail, result.feedback)
    assert result.stdout.strip() == "500500"
    assert result.timing is not None and len(result.timing.samples_ns) == 3
    assert result.score is not None and result.score > 0

    broken = _workspace(tmp_path / "broken", {"main.rs": "fn main() { let x: i32 = \"a\"; }\n"})
    failed = RustRunner(options, scratch_parent=tmp_path).run(broken)
    assert failed.status is RustRunStatus.BUILD_FAILED
    assert any(item.code == "E0308" and item.file == "main.rs" for item in failed.diagnostics.items)
