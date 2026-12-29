"""Offline structural checks for the scientific disagreement register."""

import copy
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]
REGISTER = ROOT / "docs/research/contradictions.json"


def required_text(obj, key):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing {key}")
    return value


def validate(data, root):
    if not isinstance(data, dict) or data.get("schema") != "libreevolve.contradictions.v1":
        raise ValueError("schema")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("entries")
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("entry")
        ident = required_text(entry, "id")
        if ident in ids:
            raise ValueError("duplicate id")
        ids.add(ident)
        for key in ("topic", "convention_a", "convention_b", "comparability", "review_question"):
            required_text(entry, key)
        if entry.get("status") != "unresolved":
            raise ValueError("status")
        sources = entry.get("sources")
        if not isinstance(sources, list) or len(sources) != 2:
            raise ValueError("two sources required")
        source_urls = set()
        paper_ids = set()
        for source in sources:
            if not isinstance(source, dict):
                raise ValueError("source")
            for key in ("name", "version", "locator"):
                required_text(source, key)
            url = urlparse(required_text(source, "url"))
            version_match = re.fullmatch(r"arXiv:(.+)v([1-9][0-9]*)", source["version"])
            if version_match is None:
                raise ValueError("versioned source url with section required")
            paper_id, revision = version_match.groups()
            expected_path = f"/html/{paper_id}v{revision}"
            if (url.scheme != "https" or url.netloc.lower() != "arxiv.org"
                    or url.path != expected_path or not url.fragment.strip()):
                raise ValueError("versioned source url with section required")
            if source["url"] in source_urls:
                raise ValueError("duplicate source")
            source_urls.add(source["url"])
            paper_ids.add(paper_id)
            path = required_text(source, "evidence_path")
            rel = PurePosixPath(path)
            if rel.is_absolute() or ".." in rel.parts or "\\" in path:
                raise ValueError("evidence path")
            target = (root / path).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file():
                raise ValueError("evidence path")
        if len(paper_ids) != 2:
            raise ValueError("two distinct papers required")
        experiment = entry.get("experiment")
        if not isinstance(experiment, dict):
            raise ValueError("experiment")
        for key in ("inputs", "method", "observation"):
            required_text(experiment, key)


@pytest.fixture
def register():
    return json.loads(REGISTER.read_text(encoding="utf-8"))


def test_committed_register(register):
    validate(register, ROOT)
    assert {entry["id"] for entry in register["entries"]} == {"signed-c3", "circle-acceptance"}


@pytest.mark.parametrize("field", ["name", "version", "locator", "url", "evidence_path"])
def test_missing_source_evidence_fails(register, field):
    data = copy.deepcopy(register)
    del data["entries"][0]["sources"][0][field]
    with pytest.raises(ValueError):
        validate(data, ROOT)


@pytest.mark.parametrize("field", ["inputs", "method", "observation"])
def test_missing_experiment_evidence_fails(register, field):
    data = copy.deepcopy(register)
    data["entries"][0]["experiment"][field] = " "
    with pytest.raises(ValueError):
        validate(data, ROOT)


@pytest.mark.parametrize("field", ["convention_a", "convention_b", "comparability", "review_question"])
def test_missing_conclusion_fails(register, field):
    data = copy.deepcopy(register)
    del data["entries"][0][field]
    with pytest.raises(ValueError):
        validate(data, ROOT)


def test_duplicate_and_resolved_entries_fail(register):
    data = copy.deepcopy(register)
    data["entries"][1]["id"] = data["entries"][0]["id"]
    with pytest.raises(ValueError, match="duplicate"):
        validate(data, ROOT)
    data = copy.deepcopy(register)
    data["entries"][0]["status"] = "resolved"
    with pytest.raises(ValueError, match="status"):
        validate(data, ROOT)


@pytest.mark.parametrize("path", ["docs/research/missing.md", "../outside.md", "/missing.md"])
def test_invalid_local_evidence_fails(register, path):
    data = copy.deepcopy(register)
    data["entries"][0]["sources"][0]["evidence_path"] = path
    with pytest.raises(ValueError, match="evidence path"):
        validate(data, ROOT)


def test_fewer_than_two_sources_fails(register):
    data = copy.deepcopy(register)
    data["entries"][0]["sources"].pop()
    with pytest.raises(ValueError, match="two sources"):
        validate(data, ROOT)


def test_duplicate_or_unversioned_source_fails(register):
    data = copy.deepcopy(register)
    data["entries"][0]["sources"][1] = copy.deepcopy(data["entries"][0]["sources"][0])
    with pytest.raises(ValueError, match="duplicate source"):
        validate(data, ROOT)
    data = copy.deepcopy(register)
    data["entries"][0]["sources"][0]["url"] = "https://arxiv.org/html/2511.23473#A1.SS4"
    with pytest.raises(ValueError, match="versioned"):
        validate(data, ROOT)


@pytest.mark.parametrize("url,version", [
    ("https://arxiv.org/html/2511.23473v10#A1.SS4", "arXiv:2511.23473v1"),
    ("https://arxiv.org/html/2511.23473v#A1.SS4", "arXiv:2511.23473v"),
    (
        "https://arxiv.org/html/9999.00001v1/2511.23473v1#A1.SS4",
        "arXiv:2511.23473v1",
    ),
    ("https://arxiv.org/html/2511.23473v1#   ", "arXiv:2511.23473v1"),
])
def test_invalid_arxiv_article_reference_fails(register, url, version):
    data = copy.deepcopy(register)
    source = data["entries"][0]["sources"][0]
    source["url"] = url
    source["version"] = version
    with pytest.raises(ValueError, match="versioned"):
        validate(data, ROOT)


def test_same_paper_aliases_do_not_count_as_two_sources(register):
    data = copy.deepcopy(register)
    source = data["entries"][0]["sources"][1]
    source["version"] = "arXiv:2511.23473v2"
    source["url"] = "https://arxiv.org/html/2511.23473v2#A2"
    with pytest.raises(ValueError, match="two distinct papers"):
        validate(data, ROOT)


def test_distinct_versioned_papers_can_share_a_section(register):
    data = copy.deepcopy(register)
    for source in data["entries"][0]["sources"]:
        source["url"] = source["url"].split("#", 1)[0] + "#shared-section"
    validate(data, ROOT)
