"""Static scheduling priority surfaces from supplied scores, never candidate code.

For a G by G grid, grid[j][i] is the score at CPU residual (i+1)/G and
memory residual (j+1)/G. Both outputs put the smallest residuals at bottom
left. The scale is local to the supplied grid, not a policy quality metric.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
import math
import re


# Seven equal-width priority bands, sampled from Viridis, low to high.
_COLORS = ("#440154", "#443983", "#31688e", "#21918c", "#35b779", "#90d743", "#fde725")
_SYMBOLS = ".:-=+*@"
_SIDE = 448
_LEFT = 100
_TOP = 60


@dataclass(frozen=True)
class SchedulingSurface:
    svg: str
    ascii: str


def _score(value: float) -> float:
    # Do not invoke conversion hooks on supplied objects or numeric subclasses.
    if type(value) is not int and type(value) is not float:
        raise ValueError("scores must be finite numbers")
    try:
        score = float(value)
    except OverflowError as exc:
        raise ValueError("scores must be finite numbers") from exc
    if not math.isfinite(score) or score != value:
        raise ValueError("scores must be exactly representable as finite floats")
    return score or 0.0  # Canonicalize negative zero.


def _band(value: float, low: float, high: float) -> int:
    if low == high:
        return len(_COLORS) // 2
    if not math.isfinite(high - low):
        # Opposite finite extremes can overflow their difference.
        value, low, high = value / 2, low / 2, high / 2
    fraction = (value - low) / (high - low)
    return min(int(fraction * len(_COLORS)), len(_COLORS) - 1)


def render_scheduling_surface(
    grid: Sequence[Sequence[float]], *, title: str = "Scheduling priority"
) -> SchedulingSurface:
    """Render a square of 1–256 samples per axis as SVG and an ASCII preview.

    Containers must be plain lists or tuples; scores must be built-in floats
    or integers exactly representable as finite floats. No callbacks, paths,
    source code, or lazy iterators are accepted.
    """
    if (type(grid) is not list and type(grid) is not tuple) or not 1 <= len(grid) <= 256:
        raise ValueError("expected a square grid with 1 to 256 samples per axis")
    size = len(grid)
    if any((type(row) is not list and type(row) is not tuple) or len(row) != size for row in grid):
        raise ValueError("expected a square grid")
    if type(title) is not str or not title.strip() or re.search(
        r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", title
    ):
        raise ValueError("title must be nonempty XML text")

    rows = [[_score(value) for value in row] for row in grid]
    low, high = min(map(min, rows)), max(map(max, rows))
    step = _SIDE / size
    gap = min(2.0, step / 10)
    width = step - gap
    # Show all cell values or none: missing labels could suggest missing samples.
    show_values = step >= 36 and all(
        len(str(value)) * 7.5 + 8 <= width for row in rows for value in row
    )
    heading = title if len(title) <= 24 else title[:23] + "…"
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="592" height="644" '
        'viewBox="0 0 592 644" role="img" font-family="sans-serif" '
        'font-size="13" fill="#101820" text-anchor="middle">',
        f'<title>{escape(title)}</title>',
        f'<desc>{size} by {size} priority grid. CPU residual increases right, memory '
        f'residual increases up, both from {1 / size} to 1. Priority ranges from '
        f'{low} to {high}.</desc>',
        '<rect width="592" height="644" fill="white"/>',
        f'<text x="324" y="35" font-size="19" font-weight="bold">{escape(heading)}</text>',
        '<text x="324" y="554" font-size="15">CPU residual</text>',
        '<text transform="translate(22 284) rotate(-90)" font-size="15">Memory residual</text>',
    ]
    # Label sample centers, not the cell boundaries (zero is never sampled).
    ticks = range(size) if size <= 8 else [round(i * (size - 1) / 4) for i in range(5)]
    for i in ticks:
        offset = (i + 0.5) * step
        label = format((i + 1) / size, ".3g")
        svg.append(f'<text x="{_LEFT + offset:.3f}" y="529">{label}</text>')
        svg.append(f'<text x="91" y="{_TOP + _SIDE - offset + 4:.3f}" text-anchor="end">{label}</text>')

    preview = [f"CPU residual -> 1/{size} to 1; memory residual ^ 1/{size} to 1"]
    for j in reversed(range(size)):
        y = _TOP + (size - 1 - j) * step
        symbols = []
        for i, value in enumerate(rows[j]):
            x = _LEFT + i * step
            band = _band(value, low, high)
            symbols.append(_SYMBOLS[band])
            svg.append(
                f'<rect x="{x + gap / 2:.3f}" y="{y + gap / 2:.3f}" '
                f'width="{width:.3f}" height="{width:.3f}" fill="{_COLORS[band]}">'
                f'<title>CPU residual {(i + 1) / size}, memory residual {(j + 1) / size}, '
                f'priority {value}</title></rect>'
            )
            if show_values:
                ink = "white" if band < 3 else "#101820"
                svg.append(
                    f'<text x="{x + step / 2:.3f}" y="{y + step / 2 + 4:.3f}" '
                    f'fill="{ink}" font-size="12" pointer-events="none">{value}</text>'
                )
        preview.append(" ".join(symbols))

    if low == high:
        band = _band(low, low, high)
        colors = (_COLORS[band],)
        svg.append(f'<text x="324" y="619">Constant priority: {low}</text>')
        preview.append(f"Constant priority: {low} [{_SYMBOLS[band]}]")
    else:
        colors = _COLORS
        svg.extend([
            '<text x="324" y="581">Priority</text>',
            f'<text x="100" y="627" text-anchor="start">Min {low}</text>',
            f'<text x="548" y="627" text-anchor="end">Max {high}</text>',
        ])
        preview.append(f"Priority: min {low} [{_SYMBOLS}] max {high}")
    segment = _SIDE // len(colors)
    for i, color in enumerate(colors):
        svg.append(f'<rect x="{_LEFT + i * segment}" y="589" width="{segment}" height="14" fill="{color}"/>')
    svg.append("</svg>")
    return SchedulingSurface(svg="\n".join(svg), ascii="\n".join(preview))
