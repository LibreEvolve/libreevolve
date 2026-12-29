"""Read-only illumination of a three-axis MAP-Elites state snapshot.

Each occupied cell contributes its selection score normalized to [0, 1] by
clamping to the declared performance bounds. Coverage is 100 * occupied /
(bins ** 3); QD-score is the sum of those normalized scores. Maximum is the
raw selection score, or None for an empty archive. Entropy is Shannon entropy
in nats of normalized-score weights across occupied cells, with zero weights
omitted; it is zero when their sum is zero. These measures describe cell
representatives, not the separate elite, metric, or Pareto archives.

The SVG displays axes 0 and 1 at a fixed index of axis 2, with y increasing
upwards. Empty cells and occupied cells with zero score have distinct fills.
All functions consume snapshots without modifying them. Each occupied cell
must have a valid program ID unique across the entire grid.
SVG slices are limited to 10,000 cell rectangles.
"""

from __future__ import annotations

import html
import json
import math
import sys
from fractions import Fraction
from typing import Any

from libreevolve.population.program import validate_program_identity


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be a finite number")
    return result


def _valid_label(label: object) -> bool:
    return isinstance(label, str) and bool(label) and all(
        char in "\t\n\r" or 0x20 <= ord(char) <= 0xD7FF
        or 0xE000 <= ord(char) <= 0xFFFD or 0x10000 <= ord(char) <= 0x10FFFF
        for char in label
    )


def _read(snapshot: object) -> tuple[int, list[str], list[dict[str, Any]]]:
    if not isinstance(snapshot, dict) or snapshot.get("schema") != "libreevolve.map_elites_state.v1":
        raise ValueError("unsupported MAP-Elites snapshot")
    bins = snapshot.get("bins")
    if type(bins) is not int or bins <= 0:
        raise ValueError("bins must be a positive integer")
    axes = snapshot.get("descriptor_axes")
    if (not isinstance(axes, list) or len(axes) != 3
            or not all(_valid_label(axis) for axis in axes) or len(set(axes)) != 3):
        raise ValueError("descriptor_axes must contain three distinct labels")
    bounds = snapshot.get("perf_bounds")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise ValueError("perf_bounds must contain two finite numbers")
    lo, hi = (_number(value, "perf_bounds") for value in bounds)
    if lo >= hi:
        raise ValueError("perf_bounds must be ordered")
    # Keep ratios exact until output. Even the span can exceed float range.
    lower = Fraction(lo)
    span = Fraction(hi) - lower
    records = snapshot.get("cells")
    if not isinstance(records, list):
        raise ValueError("cells must be a list")
    seen_cells: set[tuple[int, ...]] = set()
    seen_program_ids: set[str] = set()
    cells = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("cell record must be an object")
        coord = record.get("cell")
        if (not isinstance(coord, (list, tuple)) or len(coord) != 3
                or any(type(c) is not int or not 0 <= c < bins for c in coord)):
            raise ValueError("cell coordinates must be three bin indices")
        key = tuple(coord)
        if key in seen_cells:
            raise ValueError("duplicate cell coordinates")
        seen_cells.add(key)
        program_id = record.get("program_id")
        validate_program_identity(program_id)
        if program_id in seen_program_ids:
            raise ValueError("duplicate program id")
        seen_program_ids.add(program_id)
        score = _number(record.get("selection_score"), "selection_score")
        # Clamp before subtraction, avoiding overflow on out-of-bound scores.
        clamped = min(hi, max(lo, score))
        normalized = (Fraction(clamped) - lower) / span
        cells.append({"cell": list(key), "selection_score": score, "normalized_score": normalized})
    cells.sort(key=lambda cell: cell["cell"])
    return bins, list(axes), cells


def _entropy_term(probability: Fraction) -> Fraction:
    p = float(probability)
    if p < sys.float_info.min:
        # The product can still be representable when p rounds to zero.
        log_inverse = math.log(probability.denominator) - math.log(probability.numerator)
    elif p > 0.5:
        # Compute the difference before rounding a dominant weight to one.
        d = 1 - probability
        if d < sys.float_info.min:
            # Higher powers of d in -log(1-d) are below float range.
            return probability * d
        log_inverse = -math.log1p(-float(d))
    else:
        log_inverse = -math.log(p)
    return probability * Fraction(log_inverse)


def illumination_report(snapshot: object) -> dict[str, Any]:
    """Return a JSON-compatible report for bins of at most 213 decimal digits."""
    bins, axes, cells = _read(snapshot)
    # Keep the cube within 639 digits even at Python's minimum limit of 640.
    if bins >= 10**213:
        raise ValueError("bins must have at most 213 decimal digits for JSON reports")
    total = bins ** 3
    weights = [cell["normalized_score"] for cell in cells if cell["normalized_score"]]
    qd_score = sum(weights, Fraction())
    entropy = sum(_entropy_term(weight / qd_score) for weight in weights)
    for cell in cells:
        cell["normalized_score"] = float(cell["normalized_score"])
    return {
        "schema": "libreevolve.illumination.v1",
        "bins": bins,
        "descriptor_axes": axes,
        "total_cells": total,
        "occupied_cells": len(cells),
        "coverage_percent": (100 * len(cells)) / total,
        "qd_score": float(qd_score),
        "max_selection_score": max((cell["selection_score"] for cell in cells), default=None),
        "entropy": float(entropy),
        "cells": cells,
    }


def report_json(snapshot: object) -> str:
    """Serialize the report with stable ordering and a trailing newline."""
    return json.dumps(illumination_report(snapshot), sort_keys=True, ensure_ascii=True,
                      allow_nan=False, separators=(",", ":")) + "\n"


def render_svg(snapshot: object, *, slice_index: int = 0) -> str:
    """Render a deterministic SVG, rejecting slices over 10,000 cells."""
    bins, axes, cells = _read(snapshot)
    if type(slice_index) is not int or not 0 <= slice_index < bins:
        raise ValueError("slice_index must be a valid third-axis bin")
    if bins * bins > 10_000:
        raise ValueError("SVG slice exceeds the 10,000 rectangle limit")
    selected = {tuple(cell["cell"][:2]): cell for cell in cells if cell["cell"][2] == slice_index}
    size, left, top = 40, 80, 40
    width, height = left + bins * size + 30, top + bins * size + 70
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    # Rectangles are emitted bottom row first, with x increasing within each row.
    for y in range(bins):
        for x in range(bins):
            cell = selected.get((x, y))
            if cell is None:
                fill, occupied, score = "#eeeeee", "false", ""
            else:
                score_value = float(cell["normalized_score"])
                intensity = round(255 * (1 - score_value))
                fill = f"#{intensity:02x}{intensity:02x}ff"
                occupied, score = "true", format(score_value, ".17g")
            out.append(f'<rect x="{left + x * size}" y="{top + (bins - 1 - y) * size}" width="{size}" height="{size}" fill="{fill}" stroke="#555" data-occupied="{occupied}" data-score="{score}"/>')
    for i in range(bins):
        out.append(f'<text x="{left + i * size + size // 2}" y="{top + bins * size + 16}" text-anchor="middle">{i}</text>')
        out.append(f'<text x="{left - 8}" y="{top + (bins - 1 - i) * size + 25}" text-anchor="end">{i}</text>')
    # SVG textLength keeps even long labels inside the viewport independently
    # of font metrics. Avoid stretching short labels unnecessarily.
    def label(text: str, available: int) -> str:
        length = min(available, max(1, len(text) * 10))
        return (f'font-size="16" textLength="{length}" lengthAdjust="spacingAndGlyphs">'
                f'{html.escape(text, quote=True)}</text>')

    out.append(f'<text x="{left + bins * size // 2}" y="{height - 12}" text-anchor="middle" ' + label(axes[0], bins * size))
    out.append(f'<text transform="translate(18 {top + bins * size // 2}) rotate(-90)" text-anchor="middle" ' + label(axes[1], bins * size))
    out.append(f'<text x="{left}" y="22" ' + label(f'{axes[2]} = {slice_index}', width - left - 10))
    out.append('</svg>')
    return "\n".join(out) + "\n"


def _island_illumination_html(
    snapshot: object, island_id: int, slice_index: int
) -> str:
    """Render one island's whole-grid metrics and a selected SVG slice."""
    if type(island_id) is not int or island_id < 0:
        raise ValueError("island_id must be a non-negative integer")
    if not isinstance(snapshot, dict):
        raise ValueError("archive state snapshot must be an object")
    contents = snapshot.get("archive_contents")
    if not isinstance(contents, dict):
        raise ValueError("archive_contents must be an object")
    islands = contents.get("islands")
    if not isinstance(islands, list):
        raise ValueError("archive_contents.islands must be a list")

    selected_archive: object | None = None
    seen: set[int] = set()
    for entry in islands:
        if not isinstance(entry, dict):
            raise ValueError("island entry must be an object")
        candidate_id = entry.get("island_id")
        if type(candidate_id) is not int or candidate_id < 0:
            raise ValueError("island_id must be a non-negative integer")
        if candidate_id in seen:
            raise ValueError("duplicate island_id")
        seen.add(candidate_id)
        if candidate_id == island_id:
            if "archive" not in entry:
                raise ValueError("selected island is missing its archive")
            selected_archive = entry["archive"]
    if selected_archive is None:
        raise ValueError(f"island_id {island_id} was not found")

    report = illumination_report(selected_archive)
    svg = render_svg(selected_archive, slice_index=slice_index)
    maximum = report["max_selection_score"]
    maximum_text = "Unavailable" if maximum is None else format(maximum, ".17g")
    metrics = (
        ("Whole-grid coverage", f'{format(report["coverage_percent"], ".12g")}%'),
        ("Whole-grid QD-score", format(report["qd_score"], ".17g")),
        ("Maximum selection score", maximum_text),
        ("Whole-grid entropy", format(report["entropy"], ".17g")),
    )
    metric_html = "\n".join(
        f'<li><span>{html.escape(label)}</span>: '
        f'<span>{html.escape(value)}</span></li>'
        for label, value in metrics
    )
    return (
        f'<section class="island-illumination" data-island-id="{island_id}" '
        f'data-slice-index="{slice_index}">\n'
        f'<h2>Island {island_id} — Slice {slice_index}</h2>\n'
        f'<ul class="whole-grid-metrics">\n{metric_html}\n</ul>\n'
        f'<div class="displayed-slice"><h3>Displayed slice {slice_index}</h3>\n'
        f'{svg}</div>\n'
        '</section>\n'
    )
