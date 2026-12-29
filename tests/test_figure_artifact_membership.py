"""Membership checks for saved Figure 8 exhibit manifests."""
from __future__ import annotations

from copy import deepcopy

import pytest

from libreevolve.problems.benchmarks import ablation_exhibits as ex
from libreevolve.problems.benchmarks import ablation_results as res
from tests.test_ablation_exhibits import _results
from tests import _ablation_fixtures as fx

MATRIX = "matrix_tensor_decomposition"


@pytest.fixture(params=[1, 2], ids=["single-target", "multi-target"])
def manifest(request):
    if request.param == 1:
        results = res.build_ablation_results([
            res.ResultSource("toy_matrix", MATRIX, fx.runner_report())
        ])
    else:
        results = _results()
    return ex.build_figure8_exhibits(results)[1]


def _artifact(manifest, path):
    return next(row for row in manifest["artifacts"] if row["path"] == path)


def test_builder_manifest_has_unique_typed_artifacts_and_panel_svg_per_panel(manifest):
    assert ex.validate_figure8_exhibit(manifest) == []
    assert len({row["path"] for row in manifest["artifacts"]}) == len(manifest["artifacts"])
    assert _artifact(manifest, ex.CURVES_NAME)["kind"] == "curve_table_csv"
    assert _artifact(manifest, ex.SUMMARY_NAME)["kind"] == "summary_markdown"
    svg_paths = {row["path"] for row in manifest["artifacts"] if row["kind"] == "panel_svg"}
    assert {panel["artifact"] for panel in manifest["panels"]} == svg_paths
    assert len({panel["panel_id"] for panel in manifest["panels"]}) == len(manifest["panels"])


@pytest.mark.parametrize("mutation, expected", [
    (lambda m: m["artifacts"].append(deepcopy(m["artifacts"][0])), "duplicate_artifact_path"),
    (lambda m: m["artifacts"].remove(_artifact(m, ex.CURVES_NAME)), "missing_curve_table"),
    (lambda m: m["artifacts"].remove(_artifact(m, ex.SUMMARY_NAME)), "missing_summary"),
    (lambda m: _artifact(m, ex.CURVES_NAME).update(kind="summary_markdown"), "artifact_kind_mismatch"),
    (lambda m: m["panels"][0].update(artifact=ex.CURVES_NAME), "panel_artifact_kind_mismatch"),
    (lambda m: m["panels"].append(deepcopy(m["panels"][0])), "duplicate_panel_id"),
    (lambda m: m["panels"].append({**m["panels"][0], "panel_id": "extra", "artifact": m["panels"][0]["artifact"]}), "duplicate_panel_artifact"),
    (lambda m: m["artifacts"].append({**deepcopy(next(a for a in m["artifacts"] if a["kind"] == "panel_svg")), "path": "orphan.svg"}), "orphan_panel_svg"),
])
def test_rejects_artifact_membership_corruption(manifest, mutation, expected):
    changed = deepcopy(manifest)
    mutation(changed)
    codes = ex.validate_figure8_exhibit(changed)
    assert codes == sorted(set(codes))
    assert expected in codes


def test_rejects_swapped_expected_artifact_paths(manifest):
    changed = deepcopy(manifest)
    curves = _artifact(changed, ex.CURVES_NAME)
    summary = _artifact(changed, ex.SUMMARY_NAME)
    curves["path"], summary["path"] = summary["path"], curves["path"]
    assert "artifact_kind_mismatch" in ex.validate_figure8_exhibit(changed)


@pytest.mark.parametrize("field, value", [
    ("artifacts", [None]),
    ("artifacts", [{"kind": [], "path": [], "sha256": [], "bytes": []}]),
    ("panels", [None]),
    ("panels", [{"panel_id": [], "artifact": [], "series": [None]}]),
])
def test_malformed_json_containers_return_issue_codes(manifest, field, value):
    changed = deepcopy(manifest)
    changed[field] = value
    codes = ex.validate_figure8_exhibit(changed)
    assert codes == sorted(set(codes))
    assert codes


def test_unplotted_series_still_has_its_panel_svg(manifest):
    panel = manifest["panels"][0]
    assert any(series["plotted"] is False for series in panel["series"])
    assert _artifact(manifest, panel["artifact"])["kind"] == "panel_svg"



def test_two_panels_cannot_share_one_svg_through_dot_alias(tmp_path):
    manifest = ex.write_figure8_exhibits(_results(), tmp_path)
    first, second = manifest["panels"]
    original = _artifact(manifest, first["artifact"])
    replacement = _artifact(manifest, second["artifact"])
    (tmp_path / second["artifact"]).unlink()
    replacement.update(original)
    replacement["path"] = second["artifact"] = "./" + first["artifact"]

    assert ex.verify_exhibit_artifacts(manifest, tmp_path)["ok"]
    assert ex.validate_figure8_exhibit(manifest) == [
        "duplicate_artifact_path", "duplicate_panel_artifact",
    ]


def test_membership_and_kind_checks_use_relative_paths(manifest):
    curves = _artifact(manifest, ex.CURVES_NAME)
    curves["path"] = "./" + ex.CURVES_NAME
    panel = manifest["panels"][0]
    panel["artifact"] = "./" + panel["artifact"]
    assert ex.validate_figure8_exhibit(manifest) == []

    curves["kind"] = "summary_markdown"
    panel["artifact"] = ex.CURVES_NAME
    assert ex.validate_figure8_exhibit(manifest) == [
        "artifact_kind_mismatch", "orphan_panel_svg", "panel_artifact_kind_mismatch",
    ]
