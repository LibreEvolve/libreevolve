"""Offline traceability checks for the selective follow-on findings."""

import copy
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FINDINGS = ROOT / "docs/research/2511.02864/findings.json"
CATALOG = ROOT / "libreevolve/problems/benchmarks/followon_67/followon_67_problems.json"
LOCATORS = {
    ("arXiv:2511.02864v3", "§1.3"): "S1",
    ("arXiv:2511.02864v3", "§1.4"): "S1",
    ("arXiv:2511.02864v3", "§2"): "S2",
    ("arXiv:2511.02864v3", "§3"): "S3",
    ("arXiv:2511.02864v3", "§4"): "S4",
    ("arXiv:2511.02864v3", "§6"): "S6",
    ("arXiv:2511.02864v3", "Problem 6.6"): "S6.SS2",
    ("arXiv:2506.13131v1", "§3.2"): "S3.SS2",
    ("arXiv:2506.13131v1", "§2.1"): "S2.SS1",
}
EXPECTED = {
    "search-mode": ("author_reported", {"§1.3", "§2"}),
    "generalizer-mode": ("author_reported", {"§1.4", "§2"}),
    "numerical-evaluation": ("author_reported", {"§4", "Problem 6.6"}),
    "comparison-limits": ("inference", {"§3", "§6"}),
}


def validate(data, catalog):
    assert data["schema"] == "libreevolve.followon_findings.v1"
    assert data["reproduction"] == "not_reproduced"
    findings = data["findings"]
    ids = [item["id"] for item in findings]
    assert len(ids) == len(set(ids)) and set(ids) == set(EXPECTED)
    problems = {item["id"]: item for item in catalog["problems"]}
    for item in findings:
        for field in ("claim", "assumptions", "unresolved_checks"):
            assert isinstance(item[field], str) and item[field].strip()
        evidence, required_followon = EXPECTED[item["id"]]
        assert item["evidence"] == evidence
        assert item["reproduction"] == "not_reproduced"
        citations = item["citations"]
        assert citations
        for citation in citations:
            assert set(citation) == {"source", "locator", "url"}
            assert citation["locator"].strip()
            assert re.fullmatch(
                r"https://arxiv\.org/html/(2511\.02864v3|2506\.13131v1)#[A-Za-z0-9.]+",
                citation["url"],
            )
            assert citation["source"] in {"arXiv:2511.02864v3", "arXiv:2506.13131v1"}
            assert citation["url"].split("/html/")[1].split("#")[0] == citation["source"].split(":")[1]
            assert citation["url"].split("#")[1] == LOCATORS[(citation["source"], citation["locator"])]
        followon = {c["locator"] for c in citations if c["source"] == "arXiv:2511.02864v3"}
        assert required_followon <= followon
        for link in item["catalog_links"]:
            problem = problems[link["id"]]
            assert link["problem"] == problem["paper"]["problem"]
            assert link["section"] == problem["paper"]["section"]
            assert link["page"] == problem["page"]
            assert f"Problem {link['problem']}" in followon
        if item["id"] == "numerical-evaluation":
            assert item["catalog_links"] == [
                {"id": "ae-math-06", "problem": "6.6", "section": "6.2", "page": 6}
            ]
        else:
            assert not item["catalog_links"]
        if item["id"] == "comparison-limits":
            original = {c["locator"] for c in citations if c["source"] == "arXiv:2506.13131v1"}
            assert {"§3.2", "§2.1"} <= original


@pytest.fixture
def records():
    return json.loads(FINDINGS.read_text(encoding="utf-8")), json.loads(CATALOG.read_text(encoding="utf-8"))


def test_findings_and_catalog_are_consistent(records):
    validate(*records)


@pytest.mark.parametrize(
    ("source", "locator"),
    [
        ("arXiv:2511.02864v3", "§3"),
        ("arXiv:2511.02864v3", "§6"),
        ("arXiv:2506.13131v1", "§3.2"),
        ("arXiv:2506.13131v1", "§2.1"),
    ],
)
def test_rejects_missing_comparison_reference(records, source, locator):
    data, catalog = records
    comparison = next(f for f in data["findings"] if f["id"] == "comparison-limits")
    comparison["citations"] = [
        c for c in comparison["citations"] if (c["source"], c["locator"]) != (source, locator)
    ]
    with pytest.raises(AssertionError):
        validate(data, catalog)


@pytest.mark.parametrize("finding_id", EXPECTED)
def test_rejects_reclassified_evidence(records, finding_id):
    data, catalog = records
    finding = next(f for f in data["findings"] if f["id"] == finding_id)
    finding["evidence"] = "author_reported" if finding["evidence"] == "inference" else "inference"
    with pytest.raises(AssertionError):
        validate(data, catalog)


def test_records_are_read_as_utf8_under_cp1252_default(monkeypatch, request):
    original = Path.read_text
    encodings = {}

    def read_text_with_cp1252_default(path, encoding=None, errors=None):
        encodings[path] = encoding
        return original(path, encoding=encoding or "cp1252", errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text_with_cp1252_default)
    validate(*request.getfixturevalue("records"))
    assert encodings[FINDINGS] == encodings[CATALOG] == "utf-8"


def test_sdist_manifest_includes_findings():
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
    assert f"include {FINDINGS.relative_to(ROOT).as_posix()}" in manifest


@pytest.mark.parametrize("mutation", ["id", "field", "version", "locator", "anchor", "catalog_problem", "catalog_id", "reproduction", "claim_reproduction"])
def test_rejects_invalid_findings(records, mutation):
    data, catalog = copy.deepcopy(records)
    numerical = next(f for f in data["findings"] if f["id"] == "numerical-evaluation")
    if mutation == "id":
        data["findings"][0]["id"] = data["findings"][1]["id"]
    elif mutation == "field":
        numerical["assumptions"] = ""
    elif mutation == "version":
        numerical["citations"][0]["url"] = numerical["citations"][0]["url"].replace("v3", "v2")
    elif mutation == "locator":
        numerical["citations"][1]["locator"] = "Problem 6.7"
    elif mutation == "anchor":
        numerical["citations"][1]["url"] = "https://arxiv.org/html/2511.02864v3#S6.SS3"
    elif mutation == "catalog_problem":
        numerical["catalog_links"][0]["problem"] = "6.7"
    elif mutation == "catalog_id":
        numerical["catalog_links"][0]["id"] = "ae-math-07"
    elif mutation == "reproduction":
        data["reproduction"] = "reproduced"
    else:
        numerical["reproduction"] = "reproduced"
    with pytest.raises((AssertionError, KeyError)):
        validate(data, catalog)
