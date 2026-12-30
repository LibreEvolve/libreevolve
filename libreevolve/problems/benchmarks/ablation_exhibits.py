"""Figure 8-style ablation exhibits rendered from ablation results files.

:func:`write_figure8_exhibits` reads a validated
``libreevolve.ablation_results.v1`` record and writes, for every target, a
sample-efficiency panel (mean best-so-far public score against the fraction
of the shared evaluation budget, with a one-standard-deviation band), plus a
CSV of the plotted curves, a Markdown summary table and an exhibit manifest
(``libreevolve.ablation_figure8_exhibit.v1``) listing every artifact with its
SHA-256 and size.

Output is deterministic: the SVG writer is a small pure-Python renderer (no
GUI backend, no plotting dependency, no randomness), numbers are written at a
fixed precision, and no timestamp, host name or absolute path is written.
The same results file always produces byte-identical exhibits.

Every exhibit carries the results' evidence labels. Unless every completed run
was live-verified, each panel and the summary carry a visible banner saying
the curves are not live-model evidence; offline-fixture results are labelled
as fixtures. Variants that were not run (gaps) are listed as "not run" and
never drawn. Nothing here claims parity with, or reproduction of, the paper.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape

from libreevolve.problems.benchmarks._path_policy import safe_relative_path
from libreevolve.problems.benchmarks.ablation_registry import AblationRegistry, load_registry
from libreevolve.problems.benchmarks.ablation_results import (
    RESULTS_SCHEMA,
    validate_ablation_results,
)
from libreevolve.tools import ablation_runner as _runner

EXHIBIT_SCHEMA = "libreevolve.ablation_figure8_exhibit.v1"
MANIFEST_NAME = "figure8_exhibit.json"
CURVES_NAME = "figure8_curves.csv"
SUMMARY_NAME = "figure8_summary.md"
ARTIFACT_KINDS = ("panel_svg", "curve_table_csv", "summary_markdown")
ARTIFACT_SUFFIXES = {"panel_svg": ".svg", "curve_table_csv": ".csv", "summary_markdown": ".md"}
RENDERING = {
    "renderer": "libreevolve_builtin_svg_v1",
    "interactive_backend": False,
    "uses_randomness": False,
    "timestamps": False,
    "number_format": "coordinates %.2f, labels %.4g, tables %.6g",
}
SERIES_COLORS = {
    "full_system": "#1f77b4",
    "no_evolution": "#ff7f0e",
    "no_context_in_prompt": "#2ca02c",
    "no_meta_prompt_evolution": "#d62728",
    "no_full_file_evolution": "#9467bd",
    "small_base_llm_only": "#8c564b",
}
_FALLBACK_COLOR = "#7f7f7f"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# Panel geometry (SVG user units).
_W, _H = 760, 440
_LEFT, _RIGHT, _TOP, _BOTTOM = 70, 470, 86, 380


class AblationExhibitError(ValueError):
    """A results record cannot be rendered."""


# --------------------------------------------------------------------------
# Evidence banner


def evidence_banner(evidence: Mapping[str, Any]) -> tuple[str, bool]:
    """Return the banner text and whether it is a warning."""
    label = evidence.get("evidence_label")
    if evidence.get("offline_fixture") is not False:
        return "OFFLINE FIXTURE - NOT LIVE-MODEL EVIDENCE", True
    if evidence.get("live_model_verified") is not True:
        return f"NOT LIVE-MODEL VERIFIED (evidence: {label})", True
    return "Live provider responses recorded for every completed run; not a paper reproduction", False


# --------------------------------------------------------------------------
# Building (pure)


def build_figure8_exhibits(results: Mapping[str, Any], *,
                           registry: AblationRegistry | None = None) -> tuple[dict[str, str], dict[str, Any]]:
    """Render every exhibit; return ``{relative path: text}`` and the manifest."""
    registry = registry or load_registry()
    validation = validate_ablation_results(results, registry=registry)
    if not validation.ok:
        detail = "; ".join(f"{i.code}: {i.message}" for i in validation.issues)
        raise AblationExhibitError(f"ablation results are invalid: {detail}")
    files: dict[str, str] = {}
    panels = []
    used_names: set[str] = set()
    for target in results["targets"]:
        name = _panel_name(target["target_id"], used_names)
        series = _panel_series(results, registry, target)
        files[name] = render_panel_svg(results, target, series)
        panels.append({
            "panel_id": target["target_id"],
            "target_family": target["target_family"],
            "artifact": name,
            "x_axis": {"label": "Fraction of evaluation budget", "unit": "fraction", "scale": "linear"},
            "y_axis": {"label": "Mean best-so-far public score", "direction": "higher_is_better"},
            "series": [{k: s[k] for k in ("variant_id", "legend_label", "color", "plotted", "status")}
                       for s in series],
        })
    files[CURVES_NAME] = render_curve_csv(results)
    files[SUMMARY_NAME] = render_summary_markdown(results, registry=registry)
    artifacts = [
        {"kind": _kind_for(path), "path": path, "sha256": _sha256(text), "bytes": len(text.encode("utf-8"))}
        for path, text in files.items()
    ]
    banner, warning = evidence_banner(results["evidence"])
    manifest = {
        "schema": EXHIBIT_SCHEMA,
        "results_schema": RESULTS_SCHEMA,
        "results_sha256": _runner._sha256_json(results),
        "evidence": dict(results["evidence"]),
        "evidence_banner": banner,
        "evidence_warning": warning,
        "figure8_complete": results["figure8_complete"],
        "honesty_note": results["honesty_note"],
        "rendering": dict(RENDERING),
        "panels": panels,
        "artifacts": artifacts,
        "source_parity_verified": False,
    }
    return files, manifest


def write_figure8_exhibits(results: Mapping[str, Any], output_dir: str | Path, *,
                           registry: AblationRegistry | None = None) -> dict[str, Any]:
    """Write every exhibit and the manifest under ``output_dir``."""
    files, manifest = build_figure8_exhibits(results, registry=registry)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    for path, text in files.items():
        _write_text(out / path, text)
    _write_text(out / MANIFEST_NAME, json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return manifest


def _panel_name(target_id: str, used: set[str]) -> str:
    base = "figure8_panel_" + (_SAFE_NAME_RE.sub("_", target_id).strip("._") or "target")
    name, index = base + ".svg", 2
    while name in used:
        name, index = f"{base}_{index}.svg", index + 1
    used.add(name)
    return name


def _kind_for(path: str) -> str:
    if path.endswith(".svg"):
        return "panel_svg"
    return "curve_table_csv" if path.endswith(".csv") else "summary_markdown"


def _panel_series(results: Mapping[str, Any], registry: AblationRegistry,
                  target: Mapping[str, Any]) -> list[dict[str, Any]]:
    target_id = target["target_id"]
    order = registry.panel_variant_ids.get(target["target_family"], registry.variant_ids)
    present = {s["variant_id"] for s in results["curve_summaries"] if s["target_id"] == target_id}
    gaps = {g["variant_id"] for g in results["gaps"] if g["target_id"] == target_id}
    attempted = {r["variant_id"] for r in results["runs"] if r["target_id"] == target_id}
    series = []
    for variant_id in order:
        points = sorted(
            ((s["budget_fraction"], s["mean_score"], s["std_score"], s["n"])
             for s in results["curve_summaries"]
             if s["target_id"] == target_id and s["variant_id"] == variant_id),
            key=lambda p: p[0])
        plotted = variant_id in present and any(p[1] is not None for p in points)
        if plotted:
            status = "plotted"
        elif variant_id in gaps:
            status = "gap_not_run"
        elif variant_id in attempted:
            status = "no_completed_valid_run"
        else:
            status = "not_requested"
        series.append({
            "variant_id": variant_id,
            "legend_label": registry.variant(variant_id).paper_label,
            "color": SERIES_COLORS.get(variant_id, _FALLBACK_COLOR),
            "plotted": plotted,
            "status": status,
            "points": points,
        })
    return series


# --------------------------------------------------------------------------
# SVG


def render_panel_svg(results: Mapping[str, Any], target: Mapping[str, Any],
                     series: Sequence[Mapping[str, Any]]) -> str:
    banner, warning = evidence_banner(results["evidence"])
    values = [v for s in series if s["plotted"] for _, mean, std, _ in s["points"] if mean is not None
              for v in (mean - (std or 0.0), mean + (std or 0.0))]
    lo, hi = _y_domain(values)
    title = f"Ablation curves - {target['target_id']} ({target['target_family']})"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_W}" height="{_H}" '
        f'viewBox="0 0 {_W} {_H}" font-family="sans-serif" font-size="12">',
        f'<rect x="0" y="0" width="{_W}" height="{_H}" fill="#ffffff"/>',
        f'<text x="{_LEFT}" y="22" font-size="15" font-weight="bold">'
        f'{escape(title)}</text>',
        f'<rect x="{_LEFT}" y="32" width="{_W - _LEFT - 10}" height="22" '
        f'fill="{"#fde2e1" if warning else "#e6f4ea"}" stroke="{"#c0392b" if warning else "#2e7d32"}"/>',
        f'<text x="{_LEFT + 6}" y="47" font-weight="bold" fill="{"#c0392b" if warning else "#2e7d32"}">'
        f'{escape(banner)}</text>',
        f'<text x="{_LEFT}" y="72" fill="#555555">'
        f'{escape("evidence_label=" + str(results["evidence"]["evidence_label"]) + "; genuine_model_run=" + _bool(results["evidence"]["genuine_model_run"]) + "; live_model_verified=" + _bool(results["evidence"]["live_model_verified"]))}'
        f'</text>',
        f'<rect x="{_LEFT}" y="{_TOP}" width="{_RIGHT - _LEFT}" height="{_BOTTOM - _TOP}" '
        f'fill="none" stroke="#333333"/>',
    ]
    for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
        x = _x(fraction)
        out.append(f'<line x1="{x:.2f}" y1="{_BOTTOM}" x2="{x:.2f}" y2="{_BOTTOM + 5}" stroke="#333333"/>')
        out.append(f'<text x="{x:.2f}" y="{_BOTTOM + 18}" text-anchor="middle">{fraction:.4g}</text>')
    for index in range(5):
        value = lo + (hi - lo) * index / 4
        y = _y(value, lo, hi)
        out.append(f'<line x1="{_LEFT - 5}" y1="{y:.2f}" x2="{_RIGHT}" y2="{y:.2f}" stroke="#e0e0e0"/>')
        out.append(f'<text x="{_LEFT - 8}" y="{y + 4:.2f}" text-anchor="end">{value:.4g}</text>')
    out.append(f'<text x="{(_LEFT + _RIGHT) / 2:.2f}" y="{_BOTTOM + 38}" text-anchor="middle">'
               'Fraction of evaluation budget</text>')
    out.append(f'<text x="18" y="{(_TOP + _BOTTOM) / 2:.2f}" text-anchor="middle" '
               f'transform="rotate(-90 18 {(_TOP + _BOTTOM) / 2:.2f})">Mean best-so-far public score</text>')
    if not values:
        out.append(f'<text x="{(_LEFT + _RIGHT) / 2:.2f}" y="{(_TOP + _BOTTOM) / 2:.2f}" '
                   'text-anchor="middle" fill="#c0392b">no completed run with a valid score</text>')
    for s in series:
        if not s["plotted"]:
            continue
        pts = [(f, m, sd or 0.0) for f, m, sd, _ in s["points"] if m is not None]
        upper = [f"{_x(f):.2f},{_y(m + sd, lo, hi):.2f}" for f, m, sd in pts]
        lower = [f"{_x(f):.2f},{_y(m - sd, lo, hi):.2f}" for f, m, sd in reversed(pts)]
        out.append(f'<polygon points="{" ".join(upper + lower)}" fill="{s["color"]}" '
                   'fill-opacity="0.15" stroke="none"/>')
        line = " ".join(f"{_x(f):.2f},{_y(m, lo, hi):.2f}" for f, m, _ in pts)
        out.append(f'<polyline points="{line}" fill="none" stroke="{s["color"]}" stroke-width="2"/>')
        for f, m, _ in pts:
            out.append(f'<circle cx="{_x(f):.2f}" cy="{_y(m, lo, hi):.2f}" r="3" fill="{s["color"]}"/>')
    y = _TOP + 6
    for s in series:
        y += 22
        if s["plotted"]:
            n = max((p[3] for p in s["points"]), default=0)
            out.append(f'<line x1="{_RIGHT + 14}" y1="{y - 4}" x2="{_RIGHT + 38}" y2="{y - 4}" '
                       f'stroke="{s["color"]}" stroke-width="3"/>')
            label = f'{s["legend_label"]} (n={n})'
        else:
            out.append(f'<line x1="{_RIGHT + 14}" y1="{y - 4}" x2="{_RIGHT + 38}" y2="{y - 4}" '
                       'stroke="#bbbbbb" stroke-width="2" stroke-dasharray="4 3"/>')
            label = f'{s["legend_label"]} ({s["status"].replace("_", " ")})'
        out.append(f'<text x="{_RIGHT + 44}" y="{y}">{escape(label)}</text>')
    out.append(f'<text x="{_LEFT}" y="{_H - 12}" fill="#555555" font-size="10">'
               f'{escape("Band: +/- 1 sample std over seeds. Matched-budget ablation of this implementation only; not a reproduction of AlphaEvolve Figure 8.")}'
               '</text>')
    out.append('</svg>')
    return "\n".join(out) + "\n"


def _y_domain(values: Sequence[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    if math.isclose(lo, hi, rel_tol=0.0, abs_tol=1e-12):
        return lo - 0.5, hi + 0.5
    pad = (hi - lo) * 0.05
    return lo - pad, hi + pad


def _x(fraction: float) -> float:
    return _LEFT + (_RIGHT - _LEFT) * float(fraction)


def _y(value: float, lo: float, hi: float) -> float:
    return _BOTTOM - (_BOTTOM - _TOP) * (float(value) - lo) / (hi - lo)


# --------------------------------------------------------------------------
# Tables


def render_curve_csv(results: Mapping[str, Any]) -> str:
    families = {t["target_id"]: t["target_family"] for t in results["targets"]}
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["target_id", "target_family", "variant_id", "budget_fraction", "n", "mean_score",
                     "std_score", "ci95_low", "ci95_high", "evidence_label", "live_model_verified"])
    for s in results["curve_summaries"]:
        writer.writerow([s["target_id"], families[s["target_id"]], s["variant_id"],
                         _num(s["budget_fraction"]), s["n"], _num(s["mean_score"]), _num(s["std_score"]),
                         _num(s["ci95_low"]), _num(s["ci95_high"]), results["evidence"]["evidence_label"],
                         _bool(results["evidence"]["live_model_verified"])])
    return buffer.getvalue()


def render_summary_markdown(results: Mapping[str, Any], *, registry: AblationRegistry | None = None) -> str:
    registry = registry or load_registry()
    evidence = results["evidence"]
    banner, warning = evidence_banner(evidence)
    lines = [
        "# Figure 8-style ablation summary", "",
        f"> **{'WARNING: ' if warning else ''}{banner}**", "",
        f"- Evidence: `{evidence['evidence_label']}` (genuine_model_run={_bool(evidence['genuine_model_run'])}, "
        f"live_model_verified={_bool(evidence['live_model_verified'])})",
        f"- Budget axis: {results['budget_axis']} ({results['budget_unit']})",
        f"- Figure 8 panel coverage complete: {_bool(results['figure8_complete'])}",
        f"- Pairing rule: {results['pairing_rule']}", "",
        f"> {results['honesty_note']}", "",
    ]
    for source in results["sources"]:
        if source["label_downgrades"]:
            lines.append(f"- Label lowered for `{source['target_id']}`: " + "; ".join(source["label_downgrades"]))
    for target in results["targets"]:
        tid = target["target_id"]
        lines += ["", f"## {tid} ({target['target_family']})", "",
                  "| Variant | Runner arm | Completed | Failed | Invalid (reasons) | Genuine runs | "
                  "Mean @1.0 | Std | 95% CI |", "|---|---|---|---|---|---|---|---|---|"]
        finals = {s["variant_id"]: s for s in results["curve_summaries"]
                  if s["target_id"] == tid and s["budget_fraction"] == 1.0}
        gaps = {g["variant_id"]: g["reason"] for g in results["gaps"] if g["target_id"] == tid}
        for variant in registry.variants:
            vid = variant.variant_id
            mine = [r for r in results["runs"] if r["target_id"] == tid and r["variant_id"] == vid]
            if vid in gaps:
                lines.append(f"| {variant.paper_label} | {variant.runner_arm} | - | - | - | - | "
                             f"not run | - | gap: {_cell(gaps[vid])} |")
                continue
            if not mine:
                continue
            count = {st: sum(r["status"] == st for r in mine) for st in _runner.RUN_STATUSES}
            reasons = sorted({r["invalid_reason"] for r in mine if r["invalid_reason"]})
            final = finals.get(vid, {})
            ci = "-" if final.get("ci95_low") is None else \
                f"[{_num(final['ci95_low'])}, {_num(final['ci95_high'])}]"
            lines.append(
                f"| {variant.paper_label} | {variant.runner_arm} | {count['completed']} | {count['failed']} | "
                f"{count['invalid']}{' (' + ', '.join(reasons) + ')' if reasons else ''} | "
                f"{sum(r['genuine_model_run'] for r in mine)} | {_num(final.get('mean_score')) or '-'} | "
                f"{_num(final.get('std_score')) or '-'} | {ci} |")
        for key, table in sorted(results["comparisons"].get(tid, {}).items()):
            lines += ["", f"### Paired difference {key.replace('_', ' ')}", "",
                      "| Variant | n | Mean diff | 95% CI | Excluded seeds |", "|---|---|---|---|---|"]
            for vid, summary in table.items():
                excluded = ", ".join(f"{e['seed']} ({e['reason']})" for e in summary.get("excluded", []))
                ci = "-" if summary.get("ci95_low") is None else \
                    f"[{_num(summary['ci95_low'])}, {_num(summary['ci95_high'])}]"
                lines.append(f"| {vid} | {summary.get('n')} | {_num(summary.get('mean')) or '-'} | {ci} | "
                             f"{_cell(excluded) or '-'} |")
    if results["figure8_coverage"]:
        lines += ["", "## Figure 8 panel coverage", "", "| Panel | Executed | Missing |", "|---|---|---|"]
        for family, panel in results["figure8_coverage"].items():
            lines.append(f"| {family} | {', '.join(panel['executed']) or '-'} | "
                         f"{', '.join(panel['missing']) or '-'} |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Manifest validation and artifact verification


def validate_figure8_exhibit(manifest: object) -> list[str]:
    """Return typed issue codes for a manifest (empty when valid)."""
    if not isinstance(manifest, dict):
        return ["invalid_shape"]
    issues: list[str] = []
    if manifest.get("schema") != EXHIBIT_SCHEMA:
        issues.append("invalid_schema")
    if manifest.get("results_schema") != RESULTS_SCHEMA:
        issues.append("invalid_results_schema")
    if not isinstance(manifest.get("results_sha256"), str) or not _SHA256_RE.fullmatch(manifest["results_sha256"]):
        issues.append("invalid_results_sha256")
    evidence = manifest.get("evidence")
    if not isinstance(evidence, Mapping) or any(
            type(evidence.get(k)) is not bool for k in ("offline_fixture", "genuine_model_run", "live_model_verified")):
        issues.append("invalid_evidence")
    else:
        if evidence["offline_fixture"] and (evidence["live_model_verified"] or evidence["genuine_model_run"]):
            issues.append("fixture_presented_as_live")
        banner, warning = evidence_banner(evidence)
        if manifest.get("evidence_banner") != banner or manifest.get("evidence_warning") is not warning:
            issues.append("evidence_banner_mismatch")
    if manifest.get("rendering") != RENDERING:
        issues.append("invalid_rendering")
    if manifest.get("source_parity_verified") is not False:
        issues.append("parity_claimed")
    artifacts = manifest.get("artifacts")
    unsafe_paths: set[str] = set()
    artifact_kinds: dict[Path, str | None] = {}
    if not isinstance(artifacts, list) or not artifacts:
        issues.append("invalid_artifacts")
    else:
        for artifact in artifacts:
            if not isinstance(artifact, Mapping):
                issues.append("invalid_artifact_shape")
                continue
            kind = artifact.get("kind")
            if kind not in ARTIFACT_KINDS:
                issues.append("invalid_artifact_kind")
            raw_path = artifact.get("path")
            path = safe_relative_path(raw_path)
            if path is None:
                issues.append("unsafe_artifact_path")
                if isinstance(raw_path, str):
                    if raw_path in unsafe_paths:
                        issues.append("duplicate_artifact_path")
                    unsafe_paths.add(raw_path)
            else:
                if path in artifact_kinds:
                    issues.append("duplicate_artifact_path")
                artifact_kinds[path] = kind if kind in ARTIFACT_KINDS else None
                if kind in ARTIFACT_KINDS and path.suffix != ARTIFACT_SUFFIXES[kind]:
                    issues.append("artifact_kind_mismatch")
            if not isinstance(artifact.get("sha256"), str) or not _SHA256_RE.fullmatch(artifact["sha256"]):
                issues.append("invalid_artifact_sha256")
            size = artifact.get("bytes")
            if type(size) is not int or size <= 0:
                issues.append("invalid_artifact_bytes")

    expected_artifacts = (
        (Path(CURVES_NAME), "curve_table_csv", "missing_curve_table"),
        (Path(SUMMARY_NAME), "summary_markdown", "missing_summary"),
    )
    for path, kind, missing_code in expected_artifacts:
        if path not in artifact_kinds:
            issues.append(missing_code)
        elif artifact_kinds.get(path) != kind:
            issues.append("artifact_kind_mismatch")

    panels = manifest.get("panels")
    panel_ids: set[str] = set()
    panel_references: list[Path] = []
    if not isinstance(panels, list) or not panels:
        issues.append("invalid_panels")
    else:
        for panel in panels:
            if not isinstance(panel, Mapping):
                issues.append("invalid_panel_shape")
                continue
            panel_id = panel.get("panel_id")
            if not isinstance(panel_id, str) or not panel_id:
                issues.append("invalid_panel_id")
            elif panel_id in panel_ids:
                issues.append("duplicate_panel_id")
            else:
                panel_ids.add(panel_id)

            panel_path = safe_relative_path(panel.get("artifact"))
            if panel_path is None or panel_path not in artifact_kinds:
                issues.append("panel_artifact_missing")
            else:
                panel_references.append(panel_path)
                if artifact_kinds.get(panel_path) != "panel_svg" or panel_path.suffix != ".svg":
                    issues.append("panel_artifact_kind_mismatch")

            series = panel.get("series", [])
            if not isinstance(series, list):
                issues.append("invalid_series_status")
                continue
            for s in series:
                if not isinstance(s, Mapping) or (s.get("plotted") is True) != (s.get("status") == "plotted"):
                    issues.append("invalid_series_status")
                    break

    panel_svg_paths = {path for path in artifact_kinds if path.suffix == ".svg"}
    if len(panel_references) != len(set(panel_references)):
        issues.append("duplicate_panel_artifact")
    if panel_svg_paths - set(panel_references):
        issues.append("orphan_panel_svg")
    if set(panel_references) - panel_svg_paths:
        issues.append("panel_artifact_kind_mismatch")
    return sorted(set(issues))


def verify_exhibit_artifacts(manifest: Mapping[str, Any], root: str | Path) -> dict[str, Any]:
    """Re-hash every listed artifact under ``root``; never follows unsafe paths."""
    base = Path(root).resolve()
    rows = []
    for artifact in manifest.get("artifacts", []) if isinstance(manifest.get("artifacts"), list) else []:
        path = artifact.get("path") if isinstance(artifact, Mapping) else None
        row = {"path": path if isinstance(path, str) else "", "status": "verified"}
        rel = safe_relative_path(path)
        if rel is None:
            row["status"] = "unsafe_path"
        else:
            target = (base / rel).resolve()
            if not target.is_relative_to(base):
                row["status"] = "unsafe_path"
            elif not target.is_file():
                row["status"] = "missing_file"
            else:
                raw = target.read_bytes()
                if hashlib.sha256(raw).hexdigest() != artifact.get("sha256"):
                    row["status"] = "hash_mismatch"
                elif len(raw) != artifact.get("bytes"):
                    row["status"] = "bytes_mismatch"
        rows.append(row)
    return {"ok": bool(rows) and all(r["status"] == "verified" for r in rows), "artifacts": rows}


# --------------------------------------------------------------------------
# Helpers


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _num(value: Any) -> str:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return f"{value:.6g}"


def _bool(value: Any) -> str:
    return "true" if value is True else "false"


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
