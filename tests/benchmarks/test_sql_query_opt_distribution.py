"""The SQL example must survive both source and wheel builds."""

from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile


def test_sql_example_in_sdist_and_wheel(tmp_path):
    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "MANIFEST.in", "LICENSE", "README.md"):
        shutil.copy2(root / name, source / name)
    shutil.copytree(root / "libreevolve", source / "libreevolve",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    dist = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(dist)],
        cwd=source, check=True, capture_output=True, text=True,
    )
    base = "libreevolve/problems/benchmarks/sql_query_opt/"
    expected = [base + name for name in ("README.md", "metrics.yaml", "initial_programs/seed.sql", "validate.py")]
    with zipfile.ZipFile(next(dist.glob("*.whl"))) as wheel:
        for name in expected:
            assert wheel.read(name) == (root / name).read_bytes()
    with tarfile.open(next(dist.glob("*.tar.gz"))) as sdist:
        members = {member.name.split("/", 1)[-1]: member for member in sdist.getmembers()}
        for name in expected:
            assert sdist.extractfile(members[name]).read() == (root / name).read_bytes()
