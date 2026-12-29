"""Bounded, offline HTML fragments for synthetic local-report records.

These helpers consume in-memory history rows and EvoTrace summaries only. They
neither read runs nor verify candidates, and are not public-share renderers.
Rows are limited to 200, category counts to 100, and labels to 120 characters.
Only IDs, parent IDs, selected metrics and class counts are displayed. Callers
must choose labels that are appropriate to disclose in a local report.
"""

from collections.abc import Mapping, Sequence
from html import escape
from fractions import Fraction
import math

MAX_ROWS = 200
MAX_LABEL = 120
MAX_CATEGORIES = 100
# Decimal formatting works even at Python's lowest configurable digit limit.
MAX_METRIC_INTEGER = 10**640 - 1


def _label(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_LABEL:
        raise ValueError("labels must be nonempty strings of at most 120 characters")
    return value


def _text(value: str) -> str:
    return escape(value, quote=True)


def _rows(rows: Sequence[Mapping[str, object]]) -> Sequence[Mapping[str, object]]:
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence) or len(rows) > MAX_ROWS:
        raise ValueError("history must be a sequence of at most 200 rows")
    if any(not isinstance(row, Mapping) for row in rows):
        raise ValueError("history rows must be mappings")
    return rows


def _objective(objective: tuple[str, str]) -> tuple[str, str]:
    if not isinstance(objective, (tuple, list)) or len(objective) != 2:
        raise ValueError("objective must contain a metric name and direction")
    name, direction = objective
    _label(name)
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be maximize or minimize")
    return name, direction


def _number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if not -MAX_METRIC_INTEGER <= value <= MAX_METRIC_INTEGER:
            raise ValueError("integer metrics must have at most 640 digits")
        return value
    return value if isinstance(value, float) and math.isfinite(value) else None


def _position(value: int | float, low: int | float, high: int | float) -> float:
    if low == high:
        return 0.5
    # Exact ratios avoid both float overflow and rounding adjacent integers
    # together before scaling the plot.
    return float((Fraction(value) - Fraction(low)) / (Fraction(high) - Fraction(low)))


def render_pareto(
    rows: Sequence[Mapping[str, object]],
    x_objective: tuple[str, str],
    y_objective: tuple[str, str],
) -> str:
    """Render complete finite metric pairs; tied nondominated points all remain.

    Directions are explicit ("maximize" or "minimize"). Missing or non-finite
    metric pairs are omitted, never projected onto an invented second axis.
    Integer metrics with more than 640 decimal digits raise ValueError.
    """
    x_name, x_direction = _objective(x_objective)
    y_name, y_direction = _objective(y_objective)
    points = []
    for row in _rows(rows):
        metrics = row.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        x, y = _number(metrics.get(x_name)), _number(metrics.get(y_name))
        if x is None or y is None:
            continue
        points.append((_label(row.get("id")), x, y))
    heading = (f'{_text(x_name)} ({x_direction})', f'{_text(y_name)} ({y_direction})')
    out = ['<section><h2>Pareto objectives</h2>',
           f'<p>{heading[0]} / {heading[1]}</p>']
    if not points:
        return ''.join(out) + '<p>No complete finite objective pairs.</p></section>'
    xs, ys = [p[1] for p in points], [p[2] for p in points]
    out.append('<svg viewBox="0 0 400 240" role="img" aria-label="Pareto objective scatter plot">')
    out.append('<line x1="30" y1="210" x2="370" y2="210" stroke="currentColor"/>')
    out.append('<line x1="30" y1="30" x2="30" y2="210" stroke="currentColor"/>')
    table = []
    for pid, x, y in points:
        def dominates(other: tuple[str, int | float, int | float]) -> bool:
            _, ox, oy = other
            x_good = ox >= x if x_direction == 'maximize' else ox <= x
            y_good = oy >= y if y_direction == 'maximize' else oy <= y
            return x_good and y_good and (ox != x or oy != y)

        frontier = not any(dominates(other) for other in points)
        cx = 30 + 340 * _position(x, min(xs), max(xs))
        cy = 210 - 180 * _position(y, min(ys), max(ys))
        label = _text(pid)
        status = 'Pareto' if frontier else 'Dominated'
        out.append(f'<circle cx="{cx:.3f}" cy="{cy:.3f}" r="4" '
                   f'fill="{"#176b42" if frontier else "#777"}" aria-label="{label}: {status}"/>')
        table.append(f'<tr><td>{label}</td><td>{x}</td><td>{y}</td><td>{status}</td></tr>')
    out.extend(['</svg><table><caption>Objective values and Pareto membership</caption>',
                f'<thead><tr><th scope="col">Program</th><th scope="col">{heading[0]}</th>'
                f'<th scope="col">{heading[1]}</th><th scope="col">Status</th></tr></thead><tbody>',
                *table, '</tbody></table></section>'])
    return ''.join(out)


def render_lineage(rows: Sequence[Mapping[str, object]]) -> str:
    """Render recorded direct parent links, including unresolved parent IDs."""
    nodes = []
    for row in _rows(rows):
        pid = _label(row.get('id'))
        parent = row.get('parent_id')
        nodes.append((pid, None if parent is None else _label(parent)))
    ids = [pid for pid, _ in nodes]
    if len(set(ids)) != len(ids):
        raise ValueError('duplicate program IDs')
    positions = {pid: 25 + i * 24 for i, pid in enumerate(ids)}
    lane_start, lane_spacing = 270, 6
    width = max(400, lane_start + len(nodes) * lane_spacing)
    height = max(50, 25 + len(nodes) * 24)
    out = ['<section><h2>Parent lineage</h2>',
           f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Recorded parent links">']
    for i, (pid, parent) in enumerate(nodes):
        if parent in positions:
            start, end = positions[parent], positions[pid]
            lane = lane_start + i * lane_spacing
            if parent == pid:
                path = (f'M 254 {start - 2} H {lane} V {end + 8} '
                        f'H 258 V {end}')
            else:
                path = f'M 254 {start} H {lane} V {end} H 258'
            out.append(f'<path d="{path}" fill="none" stroke="currentColor"/>')
            out.append(f'<polygon points="254,{end} 260,{end - 3} 260,{end + 3}" '
                       f'fill="currentColor"/>')
    for pid, _ in nodes:
        out.append(f'<circle cx="250" cy="{positions[pid]}" r="4" '
                   f'fill="#176b42" aria-label="{_text(pid)}"/>')
    out.append('</svg><table><caption>Recorded direct parents</caption><thead><tr>'
               '<th scope="col">Program</th><th scope="col">Parent ID</th>'
               '<th scope="col">Parent status</th></tr></thead><tbody>')
    for pid, parent in nodes:
        if parent is None:
            parent_id, status = '', 'Root'
        else:
            parent_id = _text(parent)
            status = 'Resolved' if parent in positions else 'Missing'
        out.append(f'<tr><td>{_text(pid)}</td><td>{parent_id}</td><td>{status}</td></tr>')
    out.append('</tbody></table></section>')
    return ''.join(out)


def render_edit_counts(report: Mapping[str, object]) -> str:
    """Render the ``class_counts`` mapping of an EvoTrace report record."""
    counts = report.get('class_counts', {})
    if not isinstance(counts, Mapping) or len(counts) > MAX_CATEGORIES:
        raise ValueError('class_counts must be a mapping of at most 100 categories')
    entries = []
    for label, count in counts.items():
        _label(label)
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 1_000_000_000:
            raise ValueError('category counts must be nonnegative bounded integers')
        entries.append((label, count))
    out = ['<section><h2>Edit categories</h2><p>Rule-based EvoTrace counts.</p>',
           '<table><caption>Edit category counts</caption><thead><tr>'
           '<th scope="col">Category</th><th scope="col">Count</th></tr></thead><tbody>']
    for label, count in sorted(entries):
        out.append(f'<tr><td>{_text(label)}</td><td>{count}</td></tr>')
    out.append('</tbody></table></section>')
    return ''.join(out)


def render_objectives(rows: Sequence[Mapping[str, object]], objectives: Sequence[tuple[str, str]]) -> str:
    """Render one recorded objective as a table or two as a Pareto plot."""
    if len(objectives) == 2:
        return render_pareto(rows, objectives[0], objectives[1])
    if len(objectives) != 1:
        return '<section><h2>Recorded objectives</h2><p>Unavailable: objective definitions are missing.</p></section>'
    name, direction = _objective(objectives[0])
    out = [f'<section><h2>Recorded objective: {_text(name)} ({direction})</h2>',
           '<table><caption>Saved objective values</caption><thead><tr>'
           '<th scope="col">Program</th><th scope="col">Value</th></tr></thead><tbody>']
    for row in _rows(rows):
        metrics = row.get('metrics')
        value = _number(metrics.get(name)) if isinstance(metrics, Mapping) else None
        if value is not None:
            out.append(f'<tr><td>{_text(_label(row.get("id")))}</td><td>{value}</td></tr>')
    out.append('</tbody></table></section>')
    return ''.join(out)


def render_island_movements(
    movements: Sequence[Mapping[str, object]], denominator: int | None = None,
) -> str:
    """Render only migrations attributed to saved program and island IDs."""
    rows = _rows(movements)
    total = len(rows) if denominator is None else denominator
    if isinstance(total, bool) or not isinstance(total, int) or total < len(rows):
        raise ValueError('migration denominator must cover attributed records')
    out = ['<section><h2>Recorded island movements</h2>',
           f'<p>Attributed migration events: {len(rows)} of {total} recorded migration events.</p>',
           '<table><caption>Saved migration records</caption><thead><tr>'
           '<th scope="col">Program</th><th scope="col">Source island</th>'
           '<th scope="col">Target island</th></tr></thead><tbody>']
    for row in rows:
        pid = _text(_label(row.get('program_id')))
        source, target = row.get('source_island'), row.get('target_island')
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (source, target)):
            raise ValueError('island IDs must be nonnegative integers')
        out.append(f'<tr><td>{pid}</td><td>{source}</td><td>{target}</td></tr>')
    out.append('</tbody></table></section>')
    return ''.join(out)


def render_backend_rewards(backends: Sequence[Mapping[str, object]]) -> str:
    """Render reward wins with each backend's explicitly attributed denominator."""
    rows = _rows(backends)
    out = ['<section><h2>Recorded backend wins</h2>',
           '<table><caption>Positive saved rewards per attributed reward</caption><thead><tr>'
           '<th scope="col">Backend index</th><th scope="col">Wins</th>'
           '<th scope="col">Attributed rewards</th><th scope="col">Win rate</th>'
           '</tr></thead><tbody>']
    for row in rows:
        idx, wins, denominator = row.get('backend_idx'), row.get('wins'), row.get('denominator')
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (idx, wins, denominator)):
            raise ValueError('backend counts must be nonnegative integers')
        out.append(f'<tr><td>{idx}</td><td>{wins}</td><td>{denominator}</td>'
                   f'<td>{wins / denominator:.1%}</td></tr>')
    out.append('</tbody></table></section>')
    return ''.join(out)
