"""Check the Ramsey documentation and metric survive distribution builds."""

from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

from packaging.requirements import Requirement


def test_dev_dependencies_include_build_backend():
    root = Path(__file__).resolve().parents[2]
    with (root / "pyproject.toml").open("rb") as config_file:
        config = tomllib.load(config_file)
    build = next(Requirement(item) for item in config["build-system"]["requires"]
                 if Requirement(item).name == "setuptools")
    dev = next((Requirement(item) for item in config["project"]["optional-dependencies"]["dev"]
                if Requirement(item).name == "setuptools"), None)
    assert dev is not None
    assert set(build.specifier).issubset(set(dev.specifier))


def test_ramsey_data_in_sdist_and_wheel(tmp_path):
    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    shutil.copytree(root, source, ignore=shutil.ignore_patterns(
        ".git", "__pycache__", "*.egg-info", "build", "dist", ".pytest_cache"
    ))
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
