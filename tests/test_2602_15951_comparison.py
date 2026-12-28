"""Offline checks for the bounded AlphaEvolve comparison record."""

import copy
import json
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "docs/research/2602.15951/comparison.json"
MARKDOWN = RECORD.with_suffix(".md")
REFERENCE = ROOT / "docs/research/2506.13131"
TOPICS = {
    "evaluator assumptions",
    "prompt construction",
    "edit representation",
    "population updates",
    "parallel evaluation",
    "ablation evidence",
}


# Only inputs needed to exercise these MANIFEST.in entries.  In particular,
# do not copy a contributor's checkout or follow links into unrelated trees.
PACKAGING_INPUTS = (
    "pyproject.toml",
    "MANIFEST.in",
    "README.md",
    "LICENSE",
    "libreevolve/__init__.py",
    "docs/research/2602.15951/comparison.json",
    "docs/research/2506.13131/SHA256SUMS",
    "docs/research/thetaevolve/verifier-cases.json",
)


def stage_packaging_inputs(root, destination):
    destination.mkdir()
    for name in PACKAGING_INPUTS:
        relative = Path(name)
        parts = [root / Path(*relative.parts[:i]) for i in range(1, len(relative.parts) + 1)]
        if any(part.is_symlink() for part in parts) or not parts[-1].is_file():
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(parts[-1], target)


def test_sdist_contains_comparison_data(tmp_path):
    source = tmp_path / "source"
    stage_packaging_inputs(ROOT, source)
    dist = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--no-isolation", "--outdir", str(dist)],
        cwd=source, check=True, capture_output=True, text=True,
    )
    with tarfile.open(next(dist.glob("*.tar.gz")), "r:gz") as archive:
        names = {"/".join(name.split("/")[1:]) for name in archive.getnames()}
    assert {
        "docs/research/2602.15951/comparison.json",
        "docs/research/2506.13131/SHA256SUMS",
        "docs/research/thetaevolve/verifier-cases.json",
    } <= names


def test_staging_excludes_private_files(tmp_path):
    source = tmp_path / "checkout"
    source.mkdir()
    (source / "pyproject.toml").write_text("project metadata")
    (source / ".env").write_text("private")
    (source / ".venv").mkdir()
    (source / ".venv" / "private").write_text("private")
    (source / "runs").mkdir()
    (source / "runs" / "private").write_text("private")
    (source / ".worktrees").mkdir()
    (source / ".worktrees" / "private").write_text("private")

    staged = tmp_path / "staged"
    stage_packaging_inputs(source, staged)
    assert (staged / "pyproject.toml").read_text() == "project metadata"
    assert {p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()} == {"pyproject.toml"}


def test_staging_excludes_directory_symlinks(tmp_path):
    source = tmp_path / "checkout"
    source.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "2602.15951").mkdir()
    (outside / "2602.15951" / "comparison.json").write_text("private")
    (source / "docs").mkdir()
    try:
        (source / "docs" / "research").symlink_to(outside, target_is_directory=True)
        (source / "unrelated").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this host")

    staged = tmp_path / "staged"
    stage_packaging_inputs(source, staged)
    assert not any(staged.iterdir())


def validate(record):
    manifest_hash, manifest_name = (REFERENCE / "SHA256SUMS").read_text(encoding="utf-8").split()
    assert record["reference"] == {
        "edition": "2506.13131v1",
        "pdf": manifest_name,
        "source": "../2506.13131/source.md",
        "methods": "../2506.13131/methods-results.md",
        "manifest": "../2506.13131/SHA256SUMS",
    }
    assert re.fullmatch(r"[0-9a-f]{64}", manifest_hash)
    assert manifest_name == record["reference"]["edition"] + ".pdf"
    source = (REFERENCE / "source.md").read_text(encoding="utf-8")
    methods = (REFERENCE / "methods-results.md").read_text(encoding="utf-8")
    assert record["reference"]["edition"] in source
    assert record["reference"]["edition"] in methods
    for key in ("source", "methods", "manifest"):
        assert (RECORD.parent / record["reference"][key]).resolve().is_file()
    entries = record["topics"]
    assert len(entries) == len(TOPICS)
    assert {entry["topic"] for entry in entries} == TOPICS
    for entry in entries:
        assert entry["status"] == "unresolved"
        assert entry["comparison_2602"] == "Unknown: no local source evidence."
        assert entry["equivalence"] == "unproven"
        for key in ("finding", "locator", "question", "evidence"):
            assert isinstance(entry[key], str) and entry[key].strip()
        assert entry["locator"] in methods
    assert record["fair_comparison"]["budgets"]
    assert record["fair_comparison"]["metrics"]
    assert record["fair_comparison"]["seeds"]


def test_actual_record_and_local_markdown_links():
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    validate(record)
    markdown = MARKDOWN.read_text(encoding="utf-8")
    for topic in TOPICS:
        assert topic in markdown.lower()
    for target in re.findall(r"\]\(([^)]+)\)", markdown):
        if "://" not in target and not target.startswith("#"):
            assert (MARKDOWN.parent / target.split("#", 1)[0]).resolve().is_file()


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "edition", "manifest", "equivalence", "unsupported_claim"])
def test_rejects_invalid_comparison(mutation):
    record = copy.deepcopy(json.loads(RECORD.read_text(encoding="utf-8")))
    if mutation == "missing":
        record["topics"].pop()
    elif mutation == "duplicate":
        record["topics"][-1] = copy.deepcopy(record["topics"][0])
    elif mutation == "edition":
        record["reference"]["edition"] = "2506.13131v2"
    elif mutation == "manifest":
        record["reference"]["manifest"] = "../2506.16750/SHA256SUMS"
    elif mutation == "equivalence":
        record["topics"][0]["equivalence"] = "equivalent"
    else:
        record["topics"][0]["comparison_2602"] = "The systems use the same evaluator."
    with pytest.raises(AssertionError):
        validate(record)


def test_comparison_checks_with_cp932_default(monkeypatch):
    original_read_text = Path.read_text

    def read_text_with_cp932_default(self, encoding=None, errors=None):
        return original_read_text(self, encoding=encoding or "cp932", errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text_with_cp932_default)
    test_actual_record_and_local_markdown_links()
    for mutation in ("missing", "duplicate", "edition", "manifest", "equivalence", "unsupported_claim"):
        test_rejects_invalid_comparison(mutation)
