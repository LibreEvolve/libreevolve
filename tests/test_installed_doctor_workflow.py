"""Protect the installed-wheel onboarding commands in both CI shells."""

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def step(workflow, job, name):
    data = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())
    return next(item for item in data["jobs"][job]["steps"] if item.get("name") == name)


def assert_order(script, commands):
    positions = [script.index(command) for command in commands]
    assert positions == sorted(positions)


def test_release_wheel_scaffolds_and_checks_offline_outside_checkout():
    script = step("tests.yml", "release_artifact", "Install wheel and smoke CLI")["run"]
    assert "set -e" in script
    assert 'mktemp -d' in script
    assert_order(script, [
        'python -m pip install dist/*.whl',
        'cd "$smoke_root"',
        'libreevolve --help',
        'python -m libreevolve --help',
        'libreevolve init --problem circle_packing registered-task',
        'libreevolve doctor registered-task --offline',
    ])


def test_windows_wheel_checks_both_entry_points_and_propagates_failures():
    smoke = step("alpha-installed.yml", "windows-wheel", "Exercise installed onboarding outside checkout")
    assert smoke["shell"] == "pwsh"
    script = smoke["run"]
    assert '$ErrorActionPreference = "Stop"' in script
    assert 'Join-Path $env:RUNNER_TEMP' in script
    assert_order(script, [
        '& $alphaPython -m pip install $wheel',
        'Set-Location $alphaRoot',
        '& $alphaCli --help',
        '& $alphaPython -m libreevolve --help',
        '& $alphaCli init --problem circle_packing registered-task',
        '& $alphaCli doctor registered-task --offline',
        '& $alphaCli alpha init packing',
        '& $alphaCli alpha doctor packing --offline',
        '& $alphaCli run packing',
        '& $alphaCli show runs/installed-seed',
        '& $alphaCli alpha report',
        '& $alphaCli alpha export',
    ])
    lines = [line.strip() for line in script.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if line.startswith(('& $alphaCli ', '& $alphaPython ', 'python -m venv ')):
            assert lines[index + 1].startswith('if ($LASTEXITCODE -ne 0) { throw '), line


def test_release_shell_stops_after_failed_smoke_command(tmp_path):
    import os
    import shutil
    import subprocess

    import pytest

    bash = shutil.which("bash")
    if os.name == "nt" or bash is None:
        pytest.skip("the release artifact job runs in bash on Linux")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "commands.log"
    python = fake_bin / "python"
    python.write_text(
        '#!/bin/bash\n'
        'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
        '  mkdir -p "$3/bin"; : > "$3/bin/activate"\n'
        'fi\n'
        'printf "python %s\\n" "$*" >> "$SMOKE_LOG"\n'
        '[ "python $*" != "$FAIL_COMMAND" ]\n'
    )
    cli = fake_bin / "libreevolve"
    cli.write_text(
        '#!/bin/bash\n'
        'printf "libreevolve %s\\n" "$*" >> "$SMOKE_LOG"\n'
        '[ "libreevolve $*" != "$FAIL_COMMAND" ]\n'
    )
    python.chmod(0o755)
    cli.chmod(0o755)
    script = step("tests.yml", "release_artifact", "Install wheel and smoke CLI")["run"]
    commands = [
        "libreevolve --help",
        "python -m libreevolve --help",
        "libreevolve init --problem circle_packing registered-task",
        "libreevolve doctor registered-task --offline",
    ]
    for command in commands:
        log.unlink(missing_ok=True)
        env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
               "SMOKE_LOG": str(log), "FAIL_COMMAND": command}
        result = subprocess.run([bash, "-c", script], cwd=tmp_path, env=env, check=False)
        assert result.returncode != 0
        executed = log.read_text().splitlines()
        assert executed[-1] == command
