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


def test_sdist_contains_comparison_data(tmp_path):
    source = tmp_path / "source"
    shutil.copytree(
        ROOT, source,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "*.egg-info", "build", "dist"),
    )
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
    } <= names


def validate(record):
    manifest_hash, manifest_name = (REFERENCE / "SHA256SUMS").read_text().split()
    assert record["reference"] == {
        "edition": "2506.13131v1",
        "pdf": manifest_name,
        "source": "../2506.13131/source.md",
        "methods": "../2506.13131/methods-results.md",
        "manifest": "../2506.13131/SHA256SUMS",
    }
    assert re.fullmatch(r"[0-9a-f]{64}", manifest_hash)
    assert manifest_name == record["reference"]["edition"] + ".pdf"
    source = (REFERENCE / "source.md").read_text()
    methods = (REFERENCE / "methods-results.md").read_text()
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
    record = json.loads(RECORD.read_text())
    validate(record)
    markdown = MARKDOWN.read_text()
    for topic in TOPICS:
        assert topic in markdown.lower()
    for target in re.findall(r"\]\(([^)]+)\)", markdown):
        if "://" not in target and not target.startswith("#"):
            assert (MARKDOWN.parent / target.split("#", 1)[0]).resolve().is_file()


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "edition", "manifest", "equivalence", "unsupported_claim"])
def test_rejects_invalid_comparison(mutation):
    record = copy.deepcopy(json.loads(RECORD.read_text()))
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
