"""Deterministic, offline SVG rendering for ablation curves and replicate IQM.

The renderer accepts the public JSON shapes emitted by ``ablation_runner`` and
``ablation_stats``. It uses only the standard library and does not infer missing
observations or imply that synthetic fixtures reproduce a paper result.
"""
from __future__ import annotations

import hashlib
import html
import math
from collections.abc import Mapping, Sequence
from typing import Any


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('plot values must be finite numbers or null')
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('plot values must be finite numbers or null')
    return result


def _fmt(value: float) -> str:
    """Stable, compact decimal formatting for SVG coordinates and labels."""
    if value == 0:
        return '0'
    return format(value, '.8g')


def _escape(value: Any) -> str:
    text = str(value)
    if any(not (ord(char) in (9, 10, 13) or 0x20 <= ord(char) <= 0xD7FF
                or 0xE000 <= ord(char) <= 0xFFFD or 0x10000 <= ord(char) <= 0x10FFFF)
           for char in text):
        raise ValueError('labels contain characters forbidden by XML 1.0')
    return html.escape(text, quote=True)


def _axis_range(values: Sequence[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 1.0
    low, high = min(values), max(values)
    if low == high:
        pad = max(abs(low) * 0.05, 1.0)
    else:
        pad = (high - low) * 0.06
    return low - pad, high + pad


def render_figure8_svg(report: Mapping[str, Any],
                       replicate_stats: Mapping[str, Any]) -> tuple[str, str]:
    """Return a two-panel SVG and SHA-256 of its UTF-8 bytes.

    The left panel plots the runner's mean best-so-far curves at their explicit
    evaluation coordinates. The right panel plots replicate IQM and its
    bootstrap percentile interval. Arms retain report order in both panels.
    ``None`` observations are omitted, leaving visible gaps in curves.
    """
    if report.get('kind') != 'ablation_runner_report_v1':
        raise ValueError('expected an ablation runner report')
    if replicate_stats.get('kind') != 'ablation_replicate_stats_v1':
        raise ValueError('expected ablation replicate statistics')
    arms = report.get('arms')
    stats_arms = replicate_stats.get('arms')
    if not isinstance(arms, Mapping) or not isinstance(stats_arms, Mapping):
        raise ValueError('report and replicate statistics must contain arms')

    series: list[tuple[str, str, list[tuple[float, float | None, float | None, float | None]]]] = []
    y_values: list[float] = []
    budget_values: list[float] = []
    for arm_name, arm in arms.items():
        if not isinstance(arm, Mapping) or not arm.get('executed'):
            continue
        label = arm.get('plan', {}).get('name', arm_name) if isinstance(arm.get('plan'), Mapping) else arm_name
        curve = arm.get('sample_efficiency_curve', [])
        if not isinstance(curve, Sequence) or isinstance(curve, (str, bytes)):
            raise ValueError('sample_efficiency_curve must be a sequence')
        points = []
        for row in curve:
            if not isinstance(row, Mapping):
                raise ValueError('curve rows must be mappings')
            x = _number(row.get('evaluation'))
            if x is None:
                raise ValueError('curve budget coordinates cannot be null')
            budget_values.append(x)
            mean, low, high = (_number(row.get(k)) for k in ('mean', 'ci95_low', 'ci95_high'))
            points.append((x, mean, low, high))
            y_values.extend(v for v in (mean, low, high) if v is not None)
        series.append((str(arm_name), str(label), points))
        summary = stats_arms.get(arm_name, {})
        if isinstance(summary, Mapping):
            iqm = _number(summary.get('iqm'))
            ci = summary.get('iqm_ci95')
            if iqm is not None:
                y_values.append(iqm)
            if isinstance(ci, Sequence) and not isinstance(ci, (str, bytes)) and len(ci) == 2:
                y_values.extend(v for v in (_number(ci[0]), _number(ci[1])) if v is not None)
    y_min, y_max = _axis_range(y_values)
    data_x_min, data_x_max = ((min(budget_values), max(budget_values))
                              if budget_values else (0.0, 1.0))
    x_min, x_max = data_x_min, data_x_max
    if x_min == x_max:
        x_min, x_max = x_min - 0.5, x_max + 0.5

    width, height = 960, 480
    panel_top, panel_bottom = 68.0, 390.0
    left_x0, left_x1 = 72.0, 466.0
    right_x0, right_x1 = 534.0, 928.0
    palette = ('#1769aa', '#d1495b', '#2a9d8f', '#8b5cf6', '#e07a1f', '#536878')

    def ycoord(value: float) -> float:
        return panel_bottom - (value - y_min) / (y_max - y_min) * (panel_bottom - panel_top)

    def xcoord(value: float) -> float:
        return left_x0 + (value - x_min) / (x_max - x_min) * (left_x1 - left_x0)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" data-x-min="{_fmt(data_x_min)}" data-x-max="{_fmt(data_x_max)}" data-y-min="{_fmt(y_min)}" data-y-max="{_fmt(y_max)}">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<text x="480" y="28" text-anchor="middle" font-size="18">Ablation sample efficiency and replicate statistics</text>',
           '<text x="269" y="52" text-anchor="middle" font-size="14">Mean best-so-far public score</text>',
           '<text x="731" y="52" text-anchor="middle" font-size="14">Replicate IQM with bootstrap uncertainty</text>']
    for y in (panel_top, (panel_top + panel_bottom) / 2, panel_bottom):
        val = y_max - (y - panel_top) / (panel_bottom - panel_top) * (y_max - y_min)
        for x0, x1 in ((left_x0, left_x1), (right_x0, right_x1)):
            out.append(f'<line x1="{_fmt(x0)}" y1="{_fmt(y)}" x2="{_fmt(x1)}" y2="{_fmt(y)}" stroke="#ddd"/>')
        out.append(f'<text x="{_fmt(left_x0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" font-size="10">{_fmt(val)}</text>')
        out.append(f'<text x="{_fmt(right_x0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" font-size="10">{_fmt(val)}</text>')
    out.extend([f'<line x1="{_fmt(left_x0)}" y1="{_fmt(panel_bottom)}" x2="{_fmt(left_x1)}" y2="{_fmt(panel_bottom)}" stroke="#333"/>',
                f'<line x1="{_fmt(right_x0)}" y1="{_fmt(panel_bottom)}" x2="{_fmt(right_x1)}" y2="{_fmt(panel_bottom)}" stroke="#333"/>',
                f'<text x="{_fmt(left_x0)}" y="{_fmt(panel_bottom + 15)}" text-anchor="middle" font-size="10">{_fmt(data_x_min)}</text>',
                f'<text x="{_fmt(left_x1)}" y="{_fmt(panel_bottom + 15)}" text-anchor="middle" font-size="10">{_fmt(data_x_max)}</text>',
                f'<text x="269" y="438" text-anchor="middle" font-size="12">Evaluation budget</text>',
                '<text x="731" y="420" text-anchor="middle" font-size="12">Ablation arm</text>'])
    for index, (arm_name, label, points) in enumerate(series):
        color = palette[index % len(palette)]
        segment: list[str] = []
        for x, mean, low, high in points:
            if mean is None:
                if segment:
                    out.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(segment)}"/>')
                    segment = []
                continue
            cx, cy = xcoord(x), ycoord(mean)
            segment.append(f'{_fmt(cx)},{_fmt(cy)}')
            if low is not None and high is not None:
                out.append(f'<line x1="{_fmt(cx)}" y1="{_fmt(ycoord(low))}" x2="{_fmt(cx)}" y2="{_fmt(ycoord(high))}" stroke="{color}"/>')
            out.append(f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="2.5" fill="{color}"/>')
        if segment:
            out.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(segment)}"/>')
        out.append(f'<text x="{_fmt(left_x0 + 8)}" y="{_fmt(panel_top + 14 + index * 16)}" fill="{color}" font-size="11">{_escape(label)}</text>')
        summary = stats_arms.get(arm_name, {})
        iqm = _number(summary.get('iqm')) if isinstance(summary, Mapping) else None
        ci = summary.get('iqm_ci95') if isinstance(summary, Mapping) else None
        rx = right_x0 + (index + 0.5) * (right_x1 - right_x0) / max(1, len(series))
        if iqm is not None:
            if isinstance(ci, Sequence) and not isinstance(ci, (str, bytes)) and len(ci) == 2:
                low, high = _number(ci[0]), _number(ci[1])
                if low is not None and high is not None:
                    out.append(f'<line x1="{_fmt(rx)}" y1="{_fmt(ycoord(low))}" x2="{_fmt(rx)}" y2="{_fmt(ycoord(high))}" stroke="{color}" stroke-width="3"/>')
            out.append(f'<circle cx="{_fmt(rx)}" cy="{_fmt(ycoord(iqm))}" r="4" fill="{color}"/>')
        out.append(f'<text x="{_fmt(rx)}" y="{_fmt(panel_bottom + 17)}" text-anchor="middle" font-size="10">{_escape(label)}</text>')
    out.append('<text x="269" y="454" text-anchor="middle" font-size="10">95% Student-t interval for mean</text>')
    out.append('<text x="731" y="454" text-anchor="middle" font-size="10">Bootstrap 95% percentile interval for IQM</text>')
    svg = '\n'.join(out) + '\n</svg>\n'
    digest = hashlib.sha256(svg.encode('utf-8')).hexdigest()
    return svg, digest
