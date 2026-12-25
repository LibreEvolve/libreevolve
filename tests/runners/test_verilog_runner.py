"""Offline tests for the Verilog/SystemVerilog runner (#370).

No EDA tool is needed: the process runner, ``which`` and the clock are faked,
and tool output comes from recorded fixtures.  The real round trips at the end
run only where ``iverilog``/``vvp`` (and ``yosys``) are installed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from libreevolve.core.candidate_runner import ProcessOutcome
from libreevolve.core.evaluator import EvaluationStageResult
from libreevolve.runners import RUNNERS, get_runner
from libreevolve.runners.verilog import (
    FAILURE_REASON_BY_STATUS,
    VERILOG_RUNNER_SCHEMA,
    SynthesisMetrics,
    VerilogLayout,
    VerilogRunner,
    VerilogRunnerConfigError,
    VerilogRunnerOptions,
    VerilogRunStatus,
    build_iverilog_command,
    build_verilator_command,
    build_verilog_env,
    build_vvp_command,
    build_yosys_command,
    build_yosys_script,
    discover_sources,
    format_verilog_feedback,
    parse_testbench_output,
    parse_tool_version,
    parse_verilog_diagnostics,
    parse_yosys_ltp,
    parse_yosys_stat_json,
    parse_yosys_stat_text,
    portable_placeholder_paths,
    verilator_binary_path,
)

# ---------------------------------------------------------------------------
# Recorded fixtures
# ---------------------------------------------------------------------------

IVERILOG_ERRORS = (
    b"design.v:4: syntax error\r\n"
    b"design.v:4: error: Invalid module instantiation\r\n"
    b"tb.v:12: warning: Port 3 (b) of adder expects 8 bits, got 4.\r\n"
    b"/home/someone/private/lib.v:1: error: Unknown module type: secret_cell\r\n"
    b"2 error(s) during elaboration.\r\n"
)
VERILATOR_ERRORS = (
    "%Error: design.v:5:3: syntax error, unexpected endmodule\n"
    "%Warning-WIDTH: tb.v:7:9: Operator ASSIGN expects 8 bits on the Assign RHS\n"
    "%Error: Exiting due to 1 error(s)\n"
)
YOSYS_ERRORS = "design.v:3: ERROR: syntax error, unexpected TOK_ID\nERROR: Module `\\adder' not found!\n"

VVP_PASS = b"VCD info: dumpfile x.vcd opened\r\nPASS add 1\r\nPASS: add 2\r\nCYCLES=17\r\ntb.v:30: $finish called\r\n"
VVP_FAIL = "PASS a\nFAIL: sum=5 expected=6\nFAIL: carry\nCYCLES=9\n"

YOSYS_STAT_CLASSIC = """
3. Printing statistics.

=== adder ===

   Number of wires:                 14
   Number of wire bits:             38
   Number of public wires:           3
   Number of public wire bits:      24
   Number of memories:               0
   Number of memory bits:            0
   Number of processes:              0
   Number of cells:                 21
     $_AND_                          7
     $_OR_                           3
     $_XOR_                         11

"""

YOSYS_STAT_NEW = """
=== adder ===

       14 wires
       38 wire bits
        3 public wires
        3 ports
       24 port bits
       12 cells
        4   $lut
        8   $_XOR_
"""

YOSYS_STAT_HIERARCHY = """
=== leaf ===

   Number of wires:                  4
   Number of cells:                  2
     $_AND_                          2

=== top ===

   Number of wires:                  6
   Number of cells:                  3
     $_OR_                           1
     leaf                            2

=== design hierarchy ===

   top                               1
     leaf                            2

   Number of wires:                 14
   Number of cells:                  5
     $_AND_                          4
     $_OR_                           1
"""

YOSYS_STAT_LIBERTY = """
=== adder ===

   Number of wires:                 10
   Number of cells:                  4
     NAND2_X1                        3
     INV_X1                          1

   Chip area for module '\\adder': 5.320000
"""

YOSYS_STAT_JSON = json.dumps(
    {
        "creator": "Yosys 0.38",
        "modules": {
            "\\adder": {
                "num_wires": 14,
                "num_wire_bits": 38,
                "num_cells": 21,
                "num_cells_by_type": {"$_AND_": 7, "$_OR_": 3, "$_XOR_": 11},
            }
        },
        "design": {
            "num_wires": 14,
            "num_cells": 21,
            "num_cells_by_type": {"$_AND_": 7, "$_OR_": 3, "$_XOR_": 11},
            "area": 12.3456,
        },
    }
)

YOSYS_LTP = (
    "4. Executing LTP pass (find longest path).\n"
    "Longest topological path in leaf (length=3):\n"
    "    0: a\n"
    "Longest topological path in adder (length=9):\n"
)

VERSION_BANNERS = {
    "iverilog": "Icarus Verilog version 12.0 (stable) ()\n\nCopyright 1998-2020 Stephen Williams\n",
    "vvp": "Icarus Verilog runtime version 12.0 (stable) ()\r\n",
    "verilator": "Verilator 5.020 2024-01-01 rev (Debian 5.020-1)\n",
    "yosys": "Yosys 0.33 (git sha1 2584903a060)\n",
}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, step: int = 1_000) -> None:
        self.now = 0
        self.step = step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


def fake_which(available: set[str]):
    def which(name: str, path: str | None = None) -> str | None:
        base = os.path.basename(name)
        if not path or base not in available:
            return None
        return f"/opt/eda/bin/{base}"

    return which


class FakeProcess:
    """Dispatches on the tool basename; writes the artifacts each tool would."""

    def __init__(self, responses: dict[str, ProcessOutcome] | None = None, *, stat_json: str | None = YOSYS_STAT_JSON) -> None:
        self.responses = dict(responses or {})
        self.calls: list[tuple[list[str], Path, float, dict[str, str]]] = []
        self.stat_json = stat_json

    def tool_of(self, argv: list[str]) -> str:
        base = os.path.basename(argv[0])
        if base.startswith("V"):
            return "verilated"
        if "python" in base.lower() or argv[0] == sys.executable:
            # posix_rlimit_launch_args wrapper: real command follows the JSON limits.
            return self.tool_of(argv[4:])
        return base.removesuffix(".exe")

    def __call__(self, argv: list[str], cwd: Path, timeout: float, env: dict[str, str]) -> ProcessOutcome:
        self.calls.append((list(argv), cwd, timeout, dict(env)))
        tool = self.tool_of(argv)
        if len(argv) == 2 and argv[1] in ("-V", "--version"):
            return ProcessOutcome(returncode=0, stdout=VERSION_BANNERS.get(tool, ""), stderr="")
        outcome = self.responses.get(tool, ProcessOutcome(returncode=0, stdout="", stderr=""))
        if outcome.returncode == 0 and not outcome.timed_out:
            if tool == "iverilog":
                Path(argv[argv.index("-o") + 1]).write_bytes(b"#! vvp\n")
            elif tool == "verilator":
                mdir = Path(argv[argv.index("--Mdir") + 1])
                mdir.mkdir(parents=True, exist_ok=True)
                name = argv[argv.index("-o") + 1]
                (mdir / name).write_bytes(b"")
                (mdir / (name + ".exe")).write_bytes(b"")
            elif tool == "yosys":
                build = Path(argv[argv.index("-s") + 1]).parent
                (build / "stat.txt").write_text(YOSYS_STAT_CLASSIC)
                (build / "ltp.txt").write_text(YOSYS_LTP)
                if self.stat_json is not None:
                    (build / "stat.json").write_text(self.stat_json)
        return outcome


def make_workspace(root: Path, *, tb: bool = True) -> Path:
    workspace = root / "candidate"
    (workspace / "rtl").mkdir(parents=True)
    (workspace / "rtl" / "adder.v").write_text("module adder(input a, b, output y); assign y = a ^ b; endmodule\n")
    (workspace / "zz_util.sv").write_text("module util; endmodule\n")
    (workspace / "notes.txt").write_text("not verilog\n")
    if tb:
        (workspace / "tb.v").write_text("module tb; initial begin $display(\"PASS\"); $finish; end endmodule\n")
    return workspace


ENV = {"PATH": "/opt/eda/bin", "OPENAI_API_KEY": "sk-should-not-leak", "HOME": "/home/someone", "VERILATOR_ROOT": "/opt/v"}  # pragma: allowlist secret


def runner(options: VerilogRunnerOptions, process: FakeProcess, tools: set[str], tmp_path: Path, **kwargs) -> VerilogRunner:
    return VerilogRunner(
        options,
        process_runner=process,
        which=fake_which(tools),
        clock_ns=FakeClock(),
        host_env=kwargs.pop("host_env", ENV),
        scratch_parent=tmp_path,
        windows=kwargs.pop("windows", False),
        **kwargs,
    )


ICARUS = {"iverilog", "vvp"}


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"simulator": "modelsim"},
        {"synthesis": "always"},
        {"score_metric": "area"},
        {"generation": "1995"},
        {"testbench": "../tb.v"},
        {"testbench": "tb.vhd"},
        {"top": "1tb"},
        {"sources": ("tb.v",)},
        {"sources": ("a.v", "a.v")},
        {"include_dirs": ("/abs",)},
        {"synthesis": "optional"},
        {"synthesis": "required", "synth_top": "bad name"},
        {"lut_size": 1},
        {"score_metric": "cells", "synthesis": "optional", "synth_top": "adder"},
        {"sim_timeout_sec": 0},
        {"compile_timeout_sec": float("nan")},
        {"iverilog_executable": ""},
        {"extra_env_passthrough": ("BAD-NAME",)},
        {"capture_versions": "yes"},
    ],
)
def test_options_reject_invalid_values(kwargs):
    with pytest.raises(VerilogRunnerConfigError):
        VerilogRunnerOptions(**kwargs)


def test_options_defaults_and_registration():
    options = VerilogRunnerOptions()
    assert options.simulator == "iverilog"
    assert options.synthesis == "off"
    assert options.system_verilog is True
    assert get_runner("verilog") is VerilogRunner
    assert RUNNERS["verilog"] is VerilogRunner
    with pytest.raises(KeyError):
        get_runner("vhdl")


# ---------------------------------------------------------------------------
# Command and environment construction
# ---------------------------------------------------------------------------


def test_env_is_built_from_scratch_without_secrets(tmp_path):
    layout = VerilogLayout.under(tmp_path)
    env = build_verilog_env(layout, VerilogRunnerOptions(), host_env=ENV, windows=False)
    assert env["PATH"] == "/opt/eda/bin"
    assert env["VERILATOR_ROOT"] == "/opt/v"
    assert env["HOME"] == str(layout.home)
    assert env["LC_ALL"] == "C"
    assert "OPENAI_API_KEY" not in env


def test_env_windows_passthrough_is_case_insensitive(tmp_path):
    layout = VerilogLayout.under(tmp_path)
    host = {"Path": r"C:\eda\bin", "SystemRoot": r"C:\Windows", "PATHEXT": ".EXE", "SECRET_TOKEN": "x"}
    options = VerilogRunnerOptions(extra_env_passthrough=("MY_LICENSE",))
    env = build_verilog_env(layout, options, host_env={**host, "my_license": "1"}, windows=True)
    assert env["PATH"] == r"C:\eda\bin"
    assert env["SYSTEMROOT"] == r"C:\Windows"
    assert env["MY_LICENSE"] == "1"
    assert env["USERPROFILE"] == str(layout.home)
    assert "SECRET_TOKEN" not in env


def test_iverilog_vvp_and_verilator_commands(tmp_path):
    layout = VerilogLayout.under(tmp_path)
    options = VerilogRunnerOptions(top="tb", include_dirs=("inc",), generation="2005")
    argv = build_iverilog_command("iverilog", layout, options, ["rtl/adder.v"])
    assert argv == [
        "iverilog", "-g2005", "-Wall", "-s", "tb", "-o", str(layout.vvp_image), "-Iinc", "rtl/adder.v", "tb.v"
    ]
    assert build_vvp_command("vvp", layout) == ["vvp", "-n", str(layout.vvp_image)]
    vargv = build_verilator_command("verilator", layout, options, ["rtl/adder.v"])
    assert vargv[:2] == ["verilator", "--binary"]
    assert vargv[vargv.index("--top-module") + 1] == "tb"
    assert vargv[vargv.index("--Mdir") + 1] == str(layout.verilator_dir)
    assert vargv[-2:] == ["rtl/adder.v", "tb.v"]
    assert verilator_binary_path(layout, options, windows=True).name == "Vtb.exe"
    assert verilator_binary_path(layout, options, windows=False).name == "Vtb"


def test_yosys_script_quotes_paths_and_uses_forward_slashes(tmp_path):
    layout = VerilogLayout.under(tmp_path / "dir with space")
    options = VerilogRunnerOptions(synthesis="required", synth_top="adder", lut_size=4, include_dirs=("inc",))
    script = build_yosys_script(layout, options, ["rtl/adder.v", "x.sv"])
    lines = script.splitlines()
    assert lines[0] == 'read_verilog -sv -I"inc" "rtl/adder.v" "x.sv"'
    assert lines[1] == "synth -flatten -top adder -lut 4"
    assert "ltp -noff" in lines[2] and "dir with space" in lines[2] and "\\" not in lines[2]
    assert lines[-1].endswith("stat -json")
    no_json = build_yosys_script(layout, options, ["rtl/adder.v"], stat_json=False)
    assert "stat -json" not in no_json
    assert build_yosys_command("yosys", layout) == ["yosys", "-s", str(layout.yosys_script)]
    with pytest.raises(VerilogRunnerConfigError):
        build_yosys_script(layout, options, ['bad".v'])


def test_discover_sources_skips_testbench_and_links(tmp_path):
    workspace = make_workspace(tmp_path)
    assert discover_sources(workspace, VerilogRunnerOptions()) == ["rtl/adder.v", "zz_util.sv"]
    explicit = VerilogRunnerOptions(sources=("rtl/adder.v",))
    assert discover_sources(workspace, explicit) == ["rtl/adder.v"]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_iverilog_diagnostics_crlf_and_redaction():
    diags = parse_verilog_diagnostics(IVERILOG_ERRORS, tool="iverilog", roots=())
    assert diags.error_count == 3
    assert diags.warning_count == 1
    assert diags.items[0].render() == "error design.v:4: syntax error"
    assert diags.items[1].message == "Invalid module instantiation"
    external = [item for item in diags.items if item.file and item.file.startswith("<external>")]
    assert external and external[0].file == "<external>/lib.v"
    assert all("/home/someone" not in item.render() for item in diags.items)
    assert diags.items[-1].level == "warning"


def test_parse_diagnostics_tolerates_invalid_utf8_and_scrubs_workspace():
    data = b"/tmp/s/workspace/design.v:2: error: bad \xff\xfe byte\r\n"
    diags = parse_verilog_diagnostics(data, tool="iverilog", roots=("/tmp/s/workspace",))
    assert diags.total == 1
    item = diags.items[0]
    assert item.file == "design.v" and item.line == 2
    assert "\ufffd" in item.message


def test_windows_drive_paths_in_diagnostics():
    data = "C:\\Users\\someone\\lib.v:3: error: Unknown module type: x\r\n"
    diags = parse_verilog_diagnostics(data, tool="iverilog")
    assert diags.total == 1 and diags.items[0].file == "<external>/lib.v" and diags.items[0].line == 3
    inside = parse_verilog_diagnostics(
        "%Error: C:\\s\\workspace\\rtl\\adder.v:5:3: syntax error\n",
        tool="verilator",
        roots=("C:\\s\\workspace",),
    )
    assert inside.items[0].location == "rtl/adder.v:5:3"
    yosys = parse_verilog_diagnostics("D:\\w\\x.v:2: ERROR: bad\n", tool="yosys")
    assert yosys.items[0].file == "<external>/x.v"


def test_scrubbed_windows_paths_are_portable():
    assert portable_placeholder_paths("{build}\\sim.vvp") == "{build}/sim.vvp"
    assert portable_placeholder_paths("x {workspace}\\rtl\\a.v: y\\z") == "x {workspace}/rtl/a.v: y\\z"
    layout = VerilogLayout(
        scratch=Path("C:\\s"),
        workspace=Path("C:\\s\\workspace"),
        build_dir=Path("C:\\s\\build"),
        home=Path("C:\\s\\home"),
    )
    scrub = VerilogRunner()._scrubber(layout)
    assert scrub("C:\\s\\build\\sim.vvp") == "{build}/sim.vvp"
    assert scrub("C:/s/workspace/tb.v") == "{workspace}/tb.v"


def test_parse_verilator_and_yosys_diagnostics():
    vdiags = parse_verilog_diagnostics(VERILATOR_ERRORS, tool="verilator")
    assert vdiags.total == 2
    assert vdiags.items[0].location == "design.v:5:3"
    assert vdiags.items[1].code == "WIDTH" and vdiags.items[1].level == "warning"
    ydiags = parse_verilog_diagnostics(YOSYS_ERRORS, tool="yosys")
    assert ydiags.error_count == 2
    assert ydiags.items[0].location == "design.v:3"
    assert ydiags.items[1].file is None
    with pytest.raises(ValueError):
        parse_verilog_diagnostics("", tool="ghdl")


def test_feedback_is_bounded_and_counts_omitted():
    diags = parse_verilog_diagnostics(IVERILOG_ERRORS, tool="iverilog")
    text = format_verilog_feedback(diags, max_items=2, max_chars=4000, tool="iverilog")
    assert text.splitlines()[0] == "iverilog: 3 errors, 1 warning (showing 2 of 4)"
    assert text.splitlines()[-1] == "... 2 more diagnostics omitted"
    short = format_verilog_feedback(diags, max_items=8, max_chars=80)
    assert len(short) <= 80
    assert format_verilog_feedback(parse_verilog_diagnostics("", tool="yosys")) == ""


def test_parse_testbench_output_pass_fail_and_cycles():
    report = parse_testbench_output(VVP_PASS)
    assert (report.passes, report.failures, report.cycles) == (2, 0, 17)
    assert report.passed and report.follows_convention
    failing = parse_testbench_output(VVP_FAIL)
    assert (failing.passes, failing.failures, failing.cycles) == (1, 2, 9)
    assert failing.first_failure == "FAIL: sum=5 expected=6"
    assert not failing.passed
    # Tokens must start the line and stand alone; last CYCLES wins.
    tricky = parse_testbench_output("PASSED\nFAILURE\nxPASS\nCYCLES=3\nCYCLES=abc\n  CYCLES=4\r\n")
    assert (tricky.passes, tricky.failures, tricky.cycles) == (0, 0, 4)
    assert not tricky.follows_convention


def test_parse_yosys_stat_text_classic_new_hierarchy_and_liberty():
    classic = parse_yosys_stat_text(YOSYS_STAT_CLASSIC)
    assert classic is not None
    assert (classic.cells, classic.wires, classic.gate_cells, classic.lut_cells) == (21, 14, 21, 0)
    assert dict(classic.cells_by_type) == {"$_AND_": 7, "$_OR_": 3, "$_XOR_": 11}
    new = parse_yosys_stat_text(YOSYS_STAT_NEW.replace("\n", "\r\n").encode())
    assert new is not None
    assert (new.cells, new.wires, new.lut_cells, new.gate_cells) == (12, 14, 4, 8)
    assert "ports" not in dict(new.cells_by_type)
    hier = parse_yosys_stat_text(YOSYS_STAT_HIERARCHY, top="top")
    assert hier is not None and (hier.cells, hier.wires) == (5, 14)
    assert dict(hier.cells_by_type) == {"$_AND_": 4, "$_OR_": 1}
    liberty = parse_yosys_stat_text(YOSYS_STAT_LIBERTY)
    assert liberty is not None and liberty.chip_area_milli == 5320
    assert dict(liberty.cells_by_type) == {"INV_X1": 1, "NAND2_X1": 3}
    assert parse_yosys_stat_text("no stats here") is None


def test_parse_yosys_stat_json_and_embedded_log():
    metrics = parse_yosys_stat_json(YOSYS_STAT_JSON)
    assert metrics is not None
    assert (metrics.cells, metrics.wires, metrics.gate_cells, metrics.source) == (21, 14, 21, "stat_json")
    assert metrics.chip_area_milli == 12346  # 12.3456 * 1000, half-even, as an integer
    no_design = json.loads(YOSYS_STAT_JSON)
    del no_design["design"]
    embedded = "-- Running command `stat -json' --\r\n" + json.dumps(no_design) + "\r\nEnd of script.\r\n"
    from_modules = parse_yosys_stat_json(embedded.encode(), top="adder")
    assert from_modules is not None and from_modules.cells == 21 and from_modules.chip_area_milli is None
    assert parse_yosys_stat_json("{not json") is None
    assert parse_yosys_stat_json('{"design": {"num_cells": -1}}') is None
    assert parse_yosys_stat_json('{"design": {"num_cells": true}}') is None
    assert parse_yosys_stat_json("no braces") is None


def test_parse_ltp_takes_longest():
    assert parse_yosys_ltp(YOSYS_LTP) == 9
    assert parse_yosys_ltp(b"nothing") is None


def test_synthesis_metrics_are_integers():
    metrics = parse_yosys_stat_json(YOSYS_STAT_JSON)
    assert metrics is not None
    payload = metrics.with_ltp(9).to_dict()
    for key in ("cells", "wires", "lut_cells", "gate_cells", "ltp_depth", "chip_area_milli"):
        assert isinstance(payload[key], int) and not isinstance(payload[key], bool)
    assert SynthesisMetrics(cells=3).to_dict()["ltp_depth"] is None


@pytest.mark.parametrize("tool,version", [("iverilog", "12.0"), ("vvp", "12.0"), ("verilator", "5.020"), ("yosys", "0.33")])
def test_parse_tool_versions(tool, version):
    parsed = parse_tool_version(tool, VERSION_BANNERS[tool].encode(), executable=f"C:\\eda\\{tool}.exe")
    assert parsed.version == version
    assert parsed.executable == f"{tool}.exe"
    assert parsed.banner is not None and "\r" not in parsed.banner


def test_parse_tool_version_absent():
    parsed = parse_tool_version("yosys", "command not found")
    assert parsed.version is None and parsed.banner is None and parsed.executable == "yosys"


# ---------------------------------------------------------------------------
# Runner with a fake process runner
# ---------------------------------------------------------------------------


def test_icarus_pass_records_provenance_and_maps_stage(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout=VVP_PASS.decode(), stderr="")})
    result = runner(VerilogRunnerOptions(), process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    assert result.score == 1.0
    assert result.testbench is not None and result.testbench.cycles == 17
    assert result.sources == ["rtl/adder.v", "zz_util.sv"]
    assert [(t.tool, t.version) for t in result.tools] == [("iverilog", "12.0"), ("vvp", "12.0")]
    steps = [c.step for c in result.commands]
    assert steps == ["compile", "simulate"]
    compile_argv = result.commands[0].argv
    assert compile_argv[0] == "iverilog" and "{build}/sim.vvp" in compile_argv
    assert all(str(tmp_path) not in arg for c in result.commands for arg in c.argv)
    for argv, cwd, _, env in process.calls:
        assert cwd.name == "workspace"
        assert "OPENAI_API_KEY" not in env
    stage = result.to_stage_result()
    assert isinstance(stage, EvaluationStageResult)
    assert stage.passed and stage.score == 1.0 and stage.error is None
    assert stage.metrics["verilog_cycles"] == 17
    payload = stage.metadata["verilog_runner"]
    assert payload["schema"] == VERILOG_RUNNER_SCHEMA
    json.dumps(payload)
    # Scratch is removed after the run.
    assert not any(p.name.startswith("libreevolve-verilog-") for p in tmp_path.iterdir())


def test_compile_error_feedback_is_redacted(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"iverilog": ProcessOutcome(returncode=1, stdout="", stderr=IVERILOG_ERRORS.decode())})
    result = runner(VerilogRunnerOptions(), process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.COMPILE_FAILED
    assert result.failure_reason == "candidate_runner_build_failed"
    assert result.feedback.startswith("iverilog: 3 errors")
    assert "/home/someone" not in result.feedback
    assert [c.step for c in result.commands] == ["compile"]
    assert result.to_stage_result().score is None


def test_compile_failure_without_parsable_diagnostics_uses_tail(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"iverilog": ProcessOutcome(returncode=2, stdout="", stderr="internal: something odd\n")})
    result = runner(VerilogRunnerOptions(), process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.COMPILE_FAILED
    assert result.feedback == "internal: something odd"


def test_simulation_failure_and_parse_error(tmp_path):
    workspace = make_workspace(tmp_path)
    failing = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout=VVP_FAIL, stderr="")})
    result = runner(VerilogRunnerOptions(), failing, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SIM_FAILED
    assert result.failure_reason == "candidate_runner_run_failed"
    assert "2 of 3 checks failed" in result.feedback and "sum=5" in result.feedback
    silent = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="hello\n", stderr="")})
    result = runner(VerilogRunnerOptions(), silent, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.PARSE_ERROR
    crashed = FakeProcess({"vvp": ProcessOutcome(returncode=1, stdout="PASS\n", stderr="ERROR: $fatal\n")})
    result = runner(VerilogRunnerOptions(), crashed, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SIM_FAILED
    assert result.feedback == "ERROR: $fatal"


def test_timeouts_are_typed(tmp_path):
    workspace = make_workspace(tmp_path)
    options = VerilogRunnerOptions(compile_timeout_sec=5, sim_timeout_sec=2)
    slow_compile = FakeProcess({"iverilog": ProcessOutcome(returncode=None, stdout="", stderr="", timed_out=True)})
    result = runner(options, slow_compile, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.COMPILE_TIMEOUT
    assert result.failure_reason == "candidate_build_timeout"
    slow_sim = FakeProcess({"vvp": ProcessOutcome(returncode=None, stdout="PASS\n", stderr="", timed_out=True)})
    result = runner(options, slow_sim, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SIM_TIMEOUT
    assert result.failure_reason == "candidate_runner_timeout"
    assert result.commands[-1].timed_out
    sim_timeouts = [timeout for argv, _, timeout, _ in slow_sim.calls if FakeProcess().tool_of(argv) == "vvp" and len(argv) > 2]
    assert sim_timeouts == [2.0]


def test_missing_tools_skip_with_empty_path(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess()
    result = VerilogRunner(
        VerilogRunnerOptions(),
        process_runner=process,
        which=shutil.which,
        clock_ns=FakeClock(),
        host_env={"PATH": ""},
        scratch_parent=tmp_path,
    ).run(workspace)
    assert result.status is VerilogRunStatus.TOOL_UNAVAILABLE
    assert result.skipped and result.detail == "missing: iverilog,vvp"
    assert result.failure_reason == "candidate_runner_toolchain_unavailable"
    assert process.calls == []
    stage = result.to_stage_result()
    assert not stage.passed and stage.error == "candidate_runner_toolchain_unavailable"


def test_auto_simulator_falls_back_to_verilator(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"verilated": ProcessOutcome(returncode=0, stdout="PASS\nCYCLES=4\n", stderr="")})
    options = VerilogRunnerOptions(simulator="auto")
    result = runner(options, process, {"verilator"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    assert result.simulator == "verilator"
    assert [(t.tool, t.version) for t in result.tools] == [("verilator", "5.020")]
    assert os.path.basename(process.calls[-1][0][0]) == "Vtb"
    none = runner(options, FakeProcess(), set(), tmp_path).run(workspace)
    assert none.status is VerilogRunStatus.TOOL_UNAVAILABLE and none.simulator == "iverilog"


def test_verilator_windows_binary_suffix(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"verilated": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    options = VerilogRunnerOptions(simulator="verilator")
    result = runner(options, process, {"verilator"}, tmp_path, windows=True).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    assert process.calls[-1][0][0].endswith("Vtb.exe")


def test_verilator_compile_error(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"verilator": ProcessOutcome(returncode=1, stdout="", stderr=VERILATOR_ERRORS)})
    result = runner(VerilogRunnerOptions(simulator="verilator"), process, {"verilator"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.COMPILE_FAILED
    assert result.feedback.splitlines()[1] == "error design.v:5:3: syntax error, unexpected endmodule"


def test_synthesis_metrics_and_cell_score(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    options = VerilogRunnerOptions(synthesis="required", synth_top="adder", score_metric="cells")
    result = runner(options, process, ICARUS | {"yosys"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    assert result.synthesis is not None
    assert (result.synthesis.cells, result.synthesis.ltp_depth, result.synthesis.source) == (21, 9, "stat_json")
    assert result.score == pytest.approx(1 / 21)
    assert [c.step for c in result.commands] == ["compile", "simulate", "synthesize"]
    assert [t.tool for t in result.tools] == ["iverilog", "vvp", "yosys"]
    metrics = result.metrics()
    assert metrics["verilog_cells"] == 21 and metrics["verilog_ltp_depth"] == 9
    assert metrics["verilog_chip_area_milli"] == 12346


def test_synthesis_falls_back_to_text_stat_and_ltp_score(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")}, stat_json=None)
    options = VerilogRunnerOptions(synthesis="required", synth_top="adder", score_metric="ltp_depth")
    result = runner(options, process, ICARUS | {"yosys"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    assert result.synthesis is not None and result.synthesis.source == "stat_text"
    assert result.score == pytest.approx(1 / 9)


def test_synthesis_failure_and_timeout(tmp_path):
    workspace = make_workspace(tmp_path)
    options = VerilogRunnerOptions(synthesis="required", synth_top="adder")
    failing = FakeProcess(
        {
            "vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr=""),
            "yosys": ProcessOutcome(returncode=1, stdout=YOSYS_ERRORS, stderr=""),
        }
    )
    result = runner(options, failing, ICARUS | {"yosys"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SYNTH_FAILED
    assert result.feedback.startswith("yosys: 2 errors")
    slow = FakeProcess(
        {
            "vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr=""),
            "yosys": ProcessOutcome(returncode=None, stdout="", stderr="", timed_out=True),
        }
    )
    result = runner(options, slow, ICARUS | {"yosys"}, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SYNTH_TIMEOUT


def test_optional_synthesis_skips_when_yosys_missing(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    options = VerilogRunnerOptions(synthesis="optional", synth_top="adder")
    result = runner(options, process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK
    assert result.synthesis is None and result.synthesis_skipped == "yosys_unavailable"
    required = runner(VerilogRunnerOptions(synthesis="required", synth_top="adder"), FakeProcess(), ICARUS, tmp_path)
    assert required.run(workspace).detail == "missing: yosys"


def test_cycles_score_requires_cycles_line(tmp_path):
    workspace = make_workspace(tmp_path)
    options = VerilogRunnerOptions(score_metric="cycles")
    with_cycles = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\nCYCLES=8\n", stderr="")})
    assert runner(options, with_cycles, ICARUS, tmp_path).run(workspace).score == pytest.approx(0.125)
    without = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    assert runner(options, without, ICARUS, tmp_path).run(workspace).status is VerilogRunStatus.PARSE_ERROR


def test_cpu_time_limit_wraps_only_the_simulation(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    options = VerilogRunnerOptions(sim_cpu_time_sec=3, capture_versions=False)
    result = runner(options, process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.OK, result.detail
    compile_argv, sim_argv = process.calls[0][0], process.calls[1][0]
    assert os.path.basename(compile_argv[0]) == "iverilog"
    assert sim_argv[0] == sys.executable and json.loads(sim_argv[3]) == {"RLIMIT_CPU": 3}
    assert "RLIMIT_CORE" in sim_argv[2]
    # The recorded argv is the logical command, not the bootstrap wrapper.
    assert result.commands[1].argv[0] == "vvp"
    windows_process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    runner(options, windows_process, ICARUS, tmp_path, windows=True).run(workspace)
    assert os.path.basename(windows_process.calls[1][0][0]) == "vvp"


def test_policy_blocks_launch(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess()
    result = runner(
        VerilogRunnerOptions(), process, ICARUS, tmp_path, external_command_policy={"mode": "deny"}
    ).run(workspace)
    assert result.status is VerilogRunStatus.COMMAND_BLOCKED
    assert result.failure_reason == "candidate_runner_command_blocked"
    assert process.calls == []
    assert [t.version for t in result.tools] == [None, None]


def test_spawn_error_and_missing_testbench(tmp_path):
    workspace = make_workspace(tmp_path)
    process = FakeProcess({"iverilog": ProcessOutcome(returncode=None, stdout="", stderr="", spawn_error="ENOENT")})
    result = runner(VerilogRunnerOptions(capture_versions=False), process, ICARUS, tmp_path).run(workspace)
    assert result.status is VerilogRunStatus.SPAWN_ERROR
    assert result.failure_reason == "candidate_runner_spawn_error"
    no_tb = make_workspace(tmp_path / "other", tb=False)
    result = runner(VerilogRunnerOptions(), FakeProcess(), ICARUS, tmp_path).run(no_tb)
    assert result.status is VerilogRunStatus.COMPILE_FAILED and "testbench" in (result.detail or "")
    missing_src = runner(VerilogRunnerOptions(sources=("nope.v",)), FakeProcess(), ICARUS, tmp_path).run(workspace)
    assert missing_src.status is VerilogRunStatus.COMPILE_FAILED and missing_src.detail == "source not found: nope.v"


def test_workspace_symlinks_are_not_copied(tmp_path):
    workspace = make_workspace(tmp_path)
    outside = tmp_path / "outside.v"
    outside.write_text("module leak; endmodule\n")
    try:
        os.symlink(outside, workspace / "leak.v")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    process = FakeProcess({"vvp": ProcessOutcome(returncode=0, stdout="PASS\n", stderr="")})
    result = runner(VerilogRunnerOptions(), process, ICARUS, tmp_path).run(workspace)
    assert "leak.v" not in result.sources


def test_every_status_maps_to_a_reason():
    assert set(FAILURE_REASON_BY_STATUS) == set(VerilogRunStatus)
    assert FAILURE_REASON_BY_STATUS[VerilogRunStatus.OK] is None


# ---------------------------------------------------------------------------
# Real round trips (only where the tools exist)
# ---------------------------------------------------------------------------

ADDER = """module adder(input [3:0] a, input [3:0] b, output [4:0] y);
  assign y = a + b;
endmodule
"""

ADDER_TB = """module tb;
  reg [3:0] a, b; wire [4:0] y; integer i, j, cycles, bad;
  adder dut(.a(a), .b(b), .y(y));
  initial begin
    cycles = 0; bad = 0;
    for (i = 0; i < 16; i = i + 1) for (j = 0; j < 16; j = j + 1) begin
      a = i; b = j; #1; cycles = cycles + 1;
      if (y !== i + j) bad = bad + 1;
    end
    if (bad == 0) $display("PASS"); else $display("FAIL: %0d mismatches", bad);
    $display("CYCLES=%0d", cycles);
    $finish;
  end
endmodule
"""


def _write_adder(root: Path, broken: bool = False) -> Path:
    workspace = root / "rtl"
    workspace.mkdir()
    (workspace / "adder.v").write_text(ADDER.replace("a + b", "a + b +") if broken else ADDER)
    (workspace / "tb.v").write_text(ADDER_TB)
    return workspace


@pytest.mark.skipif(
    shutil.which("iverilog") is None or shutil.which("vvp") is None, reason="Icarus Verilog not installed"
)
def test_real_iverilog_round_trip(tmp_path):
    result = VerilogRunner(VerilogRunnerOptions(), scratch_parent=tmp_path).run(_write_adder(tmp_path))
    assert result.status is VerilogRunStatus.OK, (result.detail, result.feedback)
    assert result.testbench is not None and result.testbench.cycles == 256
    assert any(t.tool == "iverilog" and t.version for t in result.tools)
    broken_root = tmp_path / "broken"
    broken_root.mkdir()
    broken = VerilogRunner(VerilogRunnerOptions(), scratch_parent=tmp_path).run(_write_adder(broken_root, broken=True))
    assert broken.status is VerilogRunStatus.COMPILE_FAILED
    assert broken.diagnostics.error_count >= 1


@pytest.mark.skipif(
    shutil.which("iverilog") is None or shutil.which("vvp") is None or shutil.which("yosys") is None,
    reason="Icarus Verilog and Yosys not installed",
)
def test_real_yosys_round_trip(tmp_path):
    options = VerilogRunnerOptions(synthesis="required", synth_top="adder", score_metric="cells")
    result = VerilogRunner(options, scratch_parent=tmp_path).run(_write_adder(tmp_path))
    assert result.status is VerilogRunStatus.OK, (result.detail, result.feedback)
    assert result.synthesis is not None and result.synthesis.cells > 0
