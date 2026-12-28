"""Typed lookup over the checked-in follow-on audit."""
from __future__ import annotations

import copy
import json

import pytest

from libreevolve.problems.benchmarks import followon_67_suite as audit
from libreevolve.problems.benchmarks import math_67_registry as registry
from libreevolve.problems.benchmarks.combinatorial_geometry import baseline_spherical_code


def test_all_rows_preserve_audit_fields() -> None:
    raw = audit.load_audit()
    catalog = registry.load_registry()
    assert len(catalog.problems) == 67
    for source in raw["problems"]:
        row = catalog.lookup(source["id"])
        assert row.id == source["id"]
        assert row.page == source["page"]
        assert row.paper_problem == source["paper"]["problem"]
        assert row.paper_section == source["paper"]["section"]
        assert row.page_url == source["sources"]["page_url"]
        assert row.notebook_url == source["sources"]["notebook"]["url"]
        assert row.notebook_repository_path == source["sources"]["notebook"]["repository_path"]
        assert row.notebook_present_at_commit == source["sources"]["notebook"]["present_at_commit"]
        assert row.objective.summary == source["objective"]["summary"]
        assert row.objective.bound_side == source["objective"]["bound_side"]
        assert row.objective.direction == source["objective"]["direction"]
        assert row.objective.parameters == source["objective"]["parameters"]
        assert row.objective.quantity == source["objective"]["quantity"]
        assert row.contract.candidate_output == source["contract"]["candidate_output"]
        assert row.contract.scoring_note == source["contract"]["scoring_note"]
        assert row.contract.scoring == source["contract"]["scoring"]
        assert row.contract.constraints == source["contract"]["constraints"]
        assert row.reported.outcome == source["reported"]["outcome"]
        assert row.reported.repository_status == source["reported"]["repository_status"]
        assert row.local.verifiers == tuple(source["libreevolve"]["verifiers"])
        assert row.local.tests == tuple(source["libreevolve"]["tests"])
        assert row.local.problem_dir == source["libreevolve"]["problem_dir"]
        assert row.local.benchmark == source["libreevolve"]["benchmark"]
        assert row.notes == source.get("notes")
        assert row.local.status == source["libreevolve"]["status"]
        assert row.local.scope == source["libreevolve"]["scope"]
        for key in ("best", "previous_best", "later_best"):
            value = getattr(row.reported, key)
            assert (value.state, value.value, value.citation) == tuple(source["reported"][key][k] for k in ("state", "value", "citation"))
    assert catalog.lookup("ae-math-66").paper_problem == "44.1"
    assert catalog.lookup("ae-math-67").paper_problem == "44.2"
    assert catalog.lookup("ae-math-48").reported.best.citation.endswith("(figure caption printed after Problem 6.49)")
    with pytest.raises(KeyError):
        catalog.lookup("ae-math-68")


def test_null_notebook_preserves_unknown_fields(tmp_path) -> None:
    raw = audit.load_audit()
    source = raw["problems"][0]
    source["sources"]["notebook"] = None
    assert audit.check_audit(raw).valid
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    catalog = registry.load_registry(path)
    assert len(catalog.problems) == 67
    row = catalog.lookup(source["id"])
    assert row.notebook_url is None
    assert row.notebook_repository_path is None
    assert row.notebook_present_at_commit is None


@pytest.mark.parametrize("mutation", ["duplicate", "missing"])
def test_invalid_audit_is_rejected(tmp_path, mutation: str) -> None:
    raw = copy.deepcopy(audit.load_audit())
    if mutation == "duplicate":
        raw["problems"][1]["id"] = raw["problems"][0]["id"]
    else:
        raw["problems"].pop()
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid follow-on audit"):
        registry.load_registry(path)


def test_explicit_verifier_support_and_unsupported_contract() -> None:
    catalog = registry.load_registry()
    assert catalog.verifier("ae-math-01") is None
    with pytest.raises(KeyError):
        catalog.verifier("ae-math-68")
    verifier = catalog.verifier("ae-math-34")
    assert verifier is not None
    assert verifier(baseline_spherical_code(12, 3), dimension=3, n=12).valid
    assert not verifier([(1, 0, 0), (1, 0, 0)], dimension=3, n=2).valid
    assert {p.id for p in catalog.problems if catalog.verifier(p.id)} == {
        "ae-math-08", "ae-math-34", "ae-math-36", "ae-math-48", "ae-math-49"
    }


def test_audit_reference_cannot_select_a_different_callable(tmp_path) -> None:
    raw = audit.load_audit()
    raw["problems"][33]["libreevolve"]["verifiers"] = raw["problems"][7]["libreevolve"]["verifiers"]
    assert audit.check_audit(raw).valid
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    catalog = registry.load_registry(path)
    assert catalog.verifier("ae-math-34") is None
