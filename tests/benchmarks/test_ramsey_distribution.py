"""Check the Ramsey documentation and metric survive distribution builds."""

from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest
from packaging.requirements import Requirement
from packaging.version import Version


def test_dev_dependencies_include_build_backend():
    root = Path(__file__).resolve().parents[2]
    with (root / "pyproject.toml").open("rb") as config_file:
        config = tomllib.load(config_file)
    build = next(Requirement(item) for item in config["build-system"]["requires"]
                 if Requirement(item).name == "setuptools")
    dev = next((Requirement(item) for item in config["project"]["optional-dependencies"]["dev"]
                if Requirement(item).name == "setuptools"), None)
    assert dev is not None
    # The SPDX license string needs a recent backend, including for --no-isolation.
    (build_min,) = build.specifier
    (dev_min,) = dev.specifier
    assert build_min.operator == dev_min.operator == ">="
    assert Version(dev_min.version) >= Version(build_min.version) >= Version("77.0.3")


def _stage_source(root: Path, tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "MANIFEST.in", "LICENSE", "README.md"):
        path = root / name
        if not path.is_symlink():
            shutil.copy2(path, source)

    def ignore(directory, names):
        ignored = set()
        for name in names:
            path = Path(directory) / name
            if name.startswith(".") or name in {"__pycache__", "venv", "runs"}:
                ignored.add(name)
            elif path == tmp_path or path.is_symlink():
                ignored.add(name)
        return ignored

    package = root / "libreevolve"
    if package.is_symlink():
        raise ValueError("Expected a local libreevolve package directory")
    shutil.copytree(package, source / package.name, ignore=ignore)
    return source


@pytest.mark.parametrize("location", [".pytest-tmp", "libreevolve/temp"])
def test_stage_only_build_inputs(tmp_path, location):
    root = tmp_path / "checkout"
    package = root / "libreevolve"
    package.mkdir(parents=True)
    inputs = {"pyproject.toml", "MANIFEST.in", "LICENSE", "README.md"}
    for name in inputs | {".env", "libreevolve/__init__.py", "libreevolve/.env"}:
        (root / name).touch()
    for name in ("runs", "venv"):
        (root / name).mkdir()
    destination = root / location
    destination.mkdir()

    source = _stage_source(root, destination)
    assert {p.name for p in source.iterdir()} == inputs | {"libreevolve"}
    assert {p.name for p in (source / "libreevolve").iterdir()} == {"__init__.py"}


def test_stage_skips_symlinks(tmp_path):
    root = tmp_path / "checkout"
    package = root / "libreevolve"
    package.mkdir(parents=True)
    for name in ("pyproject.toml", "MANIFEST.in", "LICENSE"):
        (root / name).touch()
    external = tmp_path / "external"
    external.mkdir()
    try:
        (root / "README.md").symlink_to(root / "LICENSE")
        (package / "linked.py").symlink_to(root / "LICENSE")
        (package / "linked").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks unavailable")

    source = _stage_source(root, tmp_path)
    assert {p.name for p in source.iterdir()} == {
        "pyproject.toml", "MANIFEST.in", "LICENSE", "libreevolve"
    }
    assert not list((source / "libreevolve").iterdir())


def test_ramsey_data_in_sdist_and_wheel(tmp_path):
    root = Path(__file__).resolve().parents[2]
    source = _stage_source(root, tmp_path)
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(tmp_path / "dist")],
        cwd=source, check=True, capture_output=True, text=True,
    )
    expected = {
        "libreevolve/problems/benchmarks/ramsey_numbers/README.md",
        "libreevolve/problems/benchmarks/ramsey_numbers/metrics.yaml",
    }
    with zipfile.ZipFile(next((tmp_path / "dist").glob("*.whl"))) as wheel:
        for name in expected:
            assert wheel.read(name) == (root / name).read_bytes()
    with tarfile.open(next((tmp_path / "dist").glob("*.tar.gz"))) as sdist:
        names = sdist.getnames()
        for name in expected:
            member = next(n for n in names if n.split("/", 1)[-1] == name)
            assert sdist.extractfile(member).read() == (root / name).read_bytes()
