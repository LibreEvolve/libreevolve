import copy
import hashlib
import json

import pytest

from libreevolve.source_audit import bibliography


def fixtures(tmp_path):
    expected, records = {}, []
    for n in range(53):
        ident = f"fictional-{n:02}"
        candidate = {"title": f"Imaginary title {n}", "authors": ["A Example", "B Example"], "doi": f"10.1234/example-{n}", "edition": "1"}
        raw = json.dumps({"message": {"title": [candidate["title"]], "author": [{"given": "A", "family": "Example"}, {"given": "B", "family": "Example"}], "DOI": candidate["doi"], "edition-number": "1"}}).encode()
        (tmp_path / ident).write_bytes(raw)
        expected[ident] = {"title": candidate["title"], "authors": list(candidate["authors"]),
                           "doi": f"10.1234/example-{n}", "edition": "1",
                           "license_evidence": f"fictional license {n}"}
        records.append({"id": ident, "identity": {"status": "verified", "candidate": candidate, "receipt": {"url": "https://api.crossref.org/works/" + candidate["doi"], "sha256": hashlib.sha256(raw).hexdigest()}, "path": ident}, "license": {"status": "verified", "declared": f"fictional license {n}"}})
    return expected, records


def test_matches_and_deterministic_unresolved(tmp_path):
    expected, records = fixtures(tmp_path)
    report = bibliography(expected, records, tmp_path, expected_count=53)
    assert report["ok"] and report["verified_count"] == 53 and not report["unresolved"]
    records[3]["identity"] = {"status": "unresolved", "reason": "No record"}
    del expected["fictional-02"]["license_evidence"]
    records[2]["license"] = {"status": "unresolved", "reason": "No evidence"}
    report = bibliography(expected, records, tmp_path, 53)
    assert report["ok"] and report["verified_count"] == 51
    assert report["unresolved"] == ["fictional-02: license: No evidence", "fictional-03: identity: No record"]
    assert report == bibliography(dict(reversed(list(expected.items()))), records[::-1], tmp_path, 53)


@pytest.mark.parametrize("change", ["authors", "title", "edition", "doi", "endpoint", "digest", "license", "absent", "malformed"])
def test_contradictions_and_missing_evidence(tmp_path, change):
    expected, records = fixtures(tmp_path)
    row = records[0]
    identity = row["identity"]
    if change == "authors": identity["candidate"]["authors"].reverse()
    if change == "title": identity["candidate"]["title"] = "Different"
    if change == "edition": identity["candidate"]["edition"] = "2"
    if change == "doi": identity["candidate"]["doi"] = "10.1234/other"
    if change == "endpoint": identity["receipt"]["url"] = "https://example.invalid/"
    if change == "digest": identity["receipt"]["sha256"] = "0" * 64
    if change == "license": expected[row["id"]]["license_evidence"] = "different license"
    if change == "absent": identity["path"] = "missing"
    if change == "malformed": (tmp_path / row["id"]).write_bytes(b"not json")
    report = bibliography(expected, records, tmp_path, 53)
    assert not report["ok"] and report["errors"] and report["verified_count"] == 52


def test_coverage_and_invalid_statuses(tmp_path):
    expected, records = fixtures(tmp_path)
    swapped = copy.deepcopy(records)
    swapped[0]["id"] = "substitute"
    report = bibliography(expected, swapped, tmp_path, 53)
    assert not report["ok"] and "missing id: fictional-00" in report["errors"] and "unexpected id: substitute" in report["errors"]
    assert not bibliography(expected, records, tmp_path, 52)["ok"]
    with pytest.raises(ValueError): bibliography(expected, records + [records[0]], tmp_path)
    for bad in ([], {}, {"id": {}}, {"id": {"doi": "bad", "edition": "1"}},
                {"id": {"doi": "10.1234/example", "edition": ""}},
                {"id": {"doi": "10.1234/example", "edition": "1", "extra": "x"}}):
        with pytest.raises(ValueError): bibliography(bad, records, tmp_path)
    with pytest.raises(ValueError): bibliography(expected, records, tmp_path, True)
    for bad in ({}, {"status": "unresolved"}, {"status": "unresolved", "reason": "unknown", "evidence": "contradiction"}, {"status": "verified", "reason": "unknown"}):
        rows = copy.deepcopy(records)
        rows[0]["license"] = bad
        assert not bibliography(expected, rows, tmp_path)["ok"]


def test_complete_citation_substitution_and_expected_edition(tmp_path):
    expected, records = fixtures(tmp_path)
    records[0]["identity"] = copy.deepcopy(records[1]["identity"])
    records[0]["license"] = copy.deepcopy(records[1]["license"])
    report = bibliography(expected, records, tmp_path, 53)
    assert not report["ok"] and report["verified_count"] == 52
    assert "fictional-00: identity: expected identity mismatch" in report["errors"]


@pytest.mark.parametrize("field,value", [("title", "A self-consistent replacement"),
                                          ("authors", ["B Example", "A Example"])])
def test_candidate_and_receipt_must_match_independent_citation(tmp_path, field, value):
    expected, records = fixtures(tmp_path)
    candidate = records[0]["identity"]["candidate"]
    candidate[field] = value
    raw = json.loads((tmp_path / records[0]["identity"]["path"]).read_text())
    if field == "title":
        raw["message"]["title"] = [value]
    else:
        raw["message"]["author"].reverse()
    encoded = json.dumps(raw).encode()
    (tmp_path / records[0]["identity"]["path"]).write_bytes(encoded)
    records[0]["identity"]["receipt"]["sha256"] = hashlib.sha256(encoded).hexdigest()
    report = bibliography(expected, records, tmp_path, 53)
    assert not report["ok"] and report["verified_count"] == 52
    assert "fictional-00: identity: expected identity mismatch" in report["errors"]


@pytest.mark.parametrize("field", ["title", "authors"])
def test_missing_expected_citation_field_is_invalid(tmp_path, field):
    expected, records = fixtures(tmp_path)
    del expected["fictional-00"][field]
    with pytest.raises(ValueError):
        bibliography(expected, records, tmp_path, 53)


def test_expected_edition_must_match(tmp_path):
    expected, records = fixtures(tmp_path)
    expected["fictional-00"]["edition"] = "2"
    report = bibliography(expected, records, tmp_path, 53)
    assert not report["ok"] and report["verified_count"] == 52
    assert "fictional-00: identity: expected identity mismatch" in report["errors"]


def test_record_cannot_supply_its_own_license_evidence(tmp_path):
    expected, records = fixtures(tmp_path)
    records[0]["license"] = {"status": "verified", "declared": "other", "evidence": "other"}
    report = bibliography(expected, records, tmp_path)
    assert not report["ok"] and report["verified_count"] == 52
    assert report["errors"] == ["fictional-00: license: invalid verified license fields"]


def test_license_only_swap(tmp_path):
    expected, records = fixtures(tmp_path)
    records[0]["license"], records[1]["license"] = records[1]["license"], records[0]["license"]
    report = bibliography(expected, records[::-1], tmp_path)
    assert not report["ok"] and report["verified_count"] == 51
    assert report["errors"] == [
        "fictional-00: license: license mismatch",
        "fictional-01: license: license mismatch",
    ]


def test_verified_license_requires_independent_evidence(tmp_path):
    expected, records = fixtures(tmp_path)
    del expected["fictional-00"]["license_evidence"]
    report = bibliography(expected, records, tmp_path)
    assert not report["ok"] and report["verified_count"] == 52
    assert report["errors"] == ["fictional-00: license: missing license evidence"]


@pytest.mark.parametrize("bad", [None, 1, "", " ", " padded"])
def test_invalid_license_pin(tmp_path, bad):
    expected, records = fixtures(tmp_path)
    expected["fictional-00"]["license_evidence"] = bad
    with pytest.raises(ValueError, match="license evidence"):
        bibliography(expected, records, tmp_path)
