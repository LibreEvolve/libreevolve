"""Offline checks of the recipe contract; these do not build images."""

import re
import os
import platform
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RECIPES = {
    "Containerfile.python": {
        "python_sci": {
            "python3": "LIBREEVOLVE_APT_PYTHON3_VERSION",
            "python3-numpy": "LIBREEVOLVE_APT_PYTHON3_NUMPY_VERSION",
            "python3-scipy": "LIBREEVOLVE_APT_PYTHON3_SCIPY_VERSION",
            "python3-sklearn": "LIBREEVOLVE_APT_PYTHON3_SKLEARN_VERSION",
        },
    },
    "Containerfile.systems": {
        "systems_cpp_rust": {
            "gcc": "LIBREEVOLVE_APT_GCC_VERSION",
            "g++": "LIBREEVOLVE_APT_GXX_VERSION",
            "make": "LIBREEVOLVE_APT_MAKE_VERSION",
            "rustc": "LIBREEVOLVE_APT_RUSTC_VERSION",
            "cargo": "LIBREEVOLVE_APT_CARGO_VERSION",
        },
        "rtl_verilog": {
            "iverilog": "LIBREEVOLVE_APT_IVERILOG_VERSION",
            "yosys": "LIBREEVOLVE_APT_YOSYS_VERSION",
        },
    },
}


def _is_ubuntu():
    if sys.platform != "linux":
        return False
    try:
        return platform.freedesktop_os_release().get("ID") == "ubuntu"
    except OSError:
        return False


def require_guard_tools():
    missing = [tool for tool in ("sh", "dpkg", "grep", "touch") if not shutil.which(tool)]
    if os.name != "posix":
        missing.append("POSIX host")
    if missing:
        message = "version guard tests require " + ", ".join(missing)
        if _is_ubuntu():
            pytest.fail(message)
        pytest.skip(message)


def validate_recipe(text, stages):
    # Join continuations and ignore comments before checking instructions.
    text = re.sub(r"\\\n\s*", " ", text)
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert not re.search(r"(?i):latest\b|\b(?:COPY|ADD)\b", "\n".join(lines))
    starts = [i for i, line in enumerate(lines) if re.match(r"(?i)^FROM\s", line)]
    assert len(starts) == len(stages)
    assert "ARG BASE_IMAGE" in lines[:starts[0]]
    for index, (stage, packages) in enumerate(stages.items()):
        start = starts[index]
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        assert lines[start] == f"FROM ${{BASE_IMAGE}} AS {stage}"
        block = lines[start + 1 : end]
        assert "ARG BASE_IMAGE" in block
        runs = " ".join(line for line in block if line.startswith("RUN "))
        assert '${BASE_IMAGE:?}' in runs
        assert "@sha256:" in runs and "{64}" in runs
        assert [line for line in block if line.startswith("USER ")] == ["USER 65534:65534"]
        for package, version in packages.items():
            assert f"ARG {version}" in block
            assert f'${{{version}:?}}' in runs
            assert f'{package}=${{{version}}}' in runs
        assert "apt-get install" in runs


@pytest.mark.parametrize("filename", RECIPES)
def test_recipe_contract(filename):
    validate_recipe((ROOT / "containers" / filename).read_text(), RECIPES[filename])


@pytest.mark.parametrize("filename", RECIPES)
def test_missing_pins_are_rejected(filename):
    text = (ROOT / "containers" / filename).read_text()
    versions = [version for packages in RECIPES[filename].values() for version in packages.values()]
    broken_recipes = [text.replace("ARG BASE_IMAGE\n", "", 1), text.replace("${BASE_IMAGE:?}", "", 1)]
    for version in versions:
        broken_recipes.extend([text.replace(f"${{{version}:?}}", ""), text.replace(f"${{{version}}}", "unversioned")])
    for broken in broken_recipes:
        with pytest.raises(AssertionError):
            validate_recipe(broken, RECIPES[filename])


@pytest.mark.parametrize("filename", RECIPES)
def test_root_execution_is_rejected(filename):
    text = (ROOT / "containers" / filename).read_text()
    for index in range(len(RECIPES[filename])):
        pieces = text.split("USER 65534:65534")
        broken = pieces[0]
        for position, part in enumerate(pieces[1:]):
            broken += ("USER 0:0" if position == index else "USER 65534:65534") + part
        with pytest.raises(AssertionError):
            validate_recipe(broken, RECIPES[filename])


@pytest.mark.parametrize("ubuntu", [False, True])
@pytest.mark.parametrize("missing", ["sh", "dpkg", "grep", "touch"])
def test_guard_prerequisites(monkeypatch, ubuntu, missing):
    monkeypatch.setattr(shutil, "which", lambda name: None if name == missing else name)
    monkeypatch.setattr(sys.modules[__name__], "_is_ubuntu", lambda: ubuntu)
    outcome = pytest.fail.Exception if ubuntu else pytest.skip.Exception
    with pytest.raises(outcome, match=missing):
        require_guard_tools()


def test_build_and_dev_require_setuptools_with_spdx_support():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    backend = "setuptools>=77.0.3"
    assert backend in project["build-system"]["requires"]
    assert backend in project["project"]["optional-dependencies"]["dev"]


@pytest.mark.parametrize(
    ("filename", "stage", "packages"),
    [(filename, stage, packages) for filename, stages in RECIPES.items()
     for stage, packages in stages.items()],
)
def test_version_guards_run_before_apt(filename, stage, packages, tmp_path):
    import subprocess

    require_guard_tools()
    text = (ROOT / "containers" / filename).read_text()
    text = re.sub(r"\\\n\s*", " ", text)
    block = text.split(f"FROM ${{BASE_IMAGE}} AS {stage}", 1)[1].split("\nFROM ", 1)[0]
    run = next(line[4:] for line in block.splitlines() if line.startswith("RUN "))
    marker = tmp_path / "apt-called"
    apt_stub = """#!/bin/sh
touch "$APT_MARKER"
if [ "$1" = install ]; then
    printf '%s\\n' "$@" > "$APT_MARKER"
fi
"""
    for command, script in (("apt-get", apt_stub), ("rm", "#!/bin/sh\nexit 0\n")):
        stub = tmp_path / command
        stub.write_text(script)
        stub.chmod(0o755)

    # Classic Docker gives inherited ENV precedence over declared build args.
    inherited = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "APT_MARKER": str(marker),
        "PYTHON_VERSION": "3.12.16",
        "GCC_VERSION": "13.2.0",
        "YOSYS_VERSION": "0.33",
    }
    declared = set(re.findall(r"^ARG (\w+)$", block, re.MULTILINE))

    def run_stage(pins):
        marker.unlink(missing_ok=True)
        args = {"BASE_IMAGE": "debian@sha256:" + "a" * 64, **pins}
        env = {key: value for key, value in args.items() if key in declared}
        env.update(inherited)
        return subprocess.run(["sh", "-c", run], env=env, capture_output=True, text=True)

    pins = {name: f"1:2.{i}-4~deb12u1" for i, name in enumerate(packages.values())}
    result = run_stage(pins)
    assert result.returncode == 0, result.stderr
    installed = marker.read_text().splitlines()
    assert installed == ["install", "-y", "--no-install-recommends"] + [
        f"{package}={pins[name]}" for package, name in packages.items()
    ]
    for version in packages.values():
        incomplete = pins.copy()
        del incomplete[version]
        assert run_stage(incomplete).returncode != 0, version
        assert not marker.exists(), version
        for invalid in ("*", "1.*", "1?2", "1[23]", "", "1 2", "1\n2"):
            result = run_stage({**pins, version: invalid})
            assert result.returncode != 0, (version, invalid)
            assert not marker.exists(), (version, invalid)


def _build_sdist(tmp_path):
    import stat
    import subprocess

    # Setuptools stages files in its working directory even with --outdir.
    source = tmp_path / "source"
    (source / "containers").mkdir(parents=True)
    assert stat.S_ISDIR((ROOT / "containers").lstat().st_mode)
    inputs = ["pyproject.toml", "MANIFEST.in", *(f"containers/{name}" for name in RECIPES)]
    for relative in inputs:
        path = ROOT / relative
        assert stat.S_ISREG(path.lstat().st_mode), relative
        shutil.copyfile(path, source / relative, follow_symlinks=False)

    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--no-isolation", "--outdir", str(tmp_path)],
        cwd=source, check=True, capture_output=True, text=True,
    )


def test_sdist_build_uses_only_temporary_inputs(tmp_path):
    from unittest.mock import patch

    with patch("subprocess.run") as run:
        _build_sdist(tmp_path)
    # Even a short-lived setuptools staging directory affects concurrent replay.
    source = run.call_args.kwargs["cwd"].resolve()
    assert source.is_relative_to(tmp_path.resolve())
    assert {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()} == {
        "pyproject.toml", "MANIFEST.in", *(f"containers/{name}" for name in RECIPES),
    }


def test_source_distribution_contains_recipes(tmp_path):
    import tarfile

    _build_sdist(tmp_path)
    archive = next(tmp_path.glob("*.tar.gz"))
    with tarfile.open(archive) as source:
        names = source.getnames()
    for filename in RECIPES:
        assert any(name.endswith(f"/containers/{filename}") for name in names)
