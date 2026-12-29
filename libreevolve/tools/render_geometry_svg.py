"""Private, standalone SVG diagrams from explicit construction data.

Each function returns an SVGArtifact containing UTF-8 text and its SHA-256.
Circle entries are (x, y, radius), points are (x, y), hexagons are
sequences of six (x, y) vertices, and step bins are contiguous
(x_start, x_end, height) triples in increasing x order. Coordinates remain
in the caller's units; the viewBox encloses them with equal-axis scaling.
These diagrams do not validate mathematical constructions or integrate with
reports, verification, or sharing.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from html import escape
import math
from numbers import Rational, Real
from typing import Iterable


@dataclass(frozen=True)
class SVGArtifact:
    svg: str
    sha256: str


def _number(value: Real) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError('coordinates and radii must be real numbers')
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError('coordinates and radii must be finite') from exc
    if not math.isfinite(result):
        raise ValueError('coordinates and radii must be finite')
    if isinstance(value, Rational) and value.denominator == 1 and int(result) != int(value.numerator):
        raise ValueError('integer coordinate cannot be represented exactly')
    if result == 0 and value != 0:
        raise ValueError('coordinate is too small to represent')
    return result


def _exact(value: Real) -> Fraction:
    if isinstance(value, Rational):
        return Fraction(int(value.numerator), int(value.denominator))
    ratio = getattr(value, 'as_integer_ratio', None)
    if ratio is not None:
        numerator, denominator = ratio()
        return Fraction(int(numerator), int(denominator))
    # Other Real implementations may only expose conversion to float.
    return Fraction.from_float(float(value))


_Seen = dict[tuple[int, float], Fraction]


def _row(value: Iterable[Real], length: int, seen: _Seen) -> tuple[float, ...]:
    try:
        original = tuple(value)
        row = tuple(_number(item) for item in original)
    except TypeError as exc:
        raise ValueError('invalid construction data') from exc
    if len(row) != length:
        raise ValueError(f'expected {length} values')
    # Compare within each field so unrelated axes can share a float.
    for column, number in enumerate(row):
        item = _exact(original[column])
        if seen.setdefault((column, number), item) != item:
            raise ValueError('distinct values round to the same coordinate')
    return row


def _fmt(value: float) -> str:
    return format(value, '.17g') if value else '0'


def _decimal(value: float) -> Fraction:
    return Fraction(_fmt(value))


def _title(value: str) -> str:
    if not isinstance(value, str) or any(
        not (ord(c) in (9, 10, 13) or 0x20 <= ord(c) <= 0xD7FF
             or 0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF)
        for c in value
    ):
        raise ValueError('title must contain valid XML text')
    return escape(value, quote=True)


def _artifact(shapes: list[str], bounds: list[tuple[Fraction, Fraction]], title: str) -> SVGArtifact:
    if not bounds:
        raise ValueError('construction must not be empty')
    xs, ys = zip(*bounds)
    xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    try:
        base_left, base_top = float(xmin), float(ymin)
        base_width, base_height = float(xmax - xmin), float(ymax - ymin)
    except OverflowError as exc:
        raise ValueError('geometry is too large to render') from exc
    span = max(base_width, base_height)
    padding = span * 0.05 if span else 0.5

    # The SVG contains decimal tokens, which can differ from the exact floats.
    # Compare those tokens with the emitted geometry and round outwards.
    def lower(edge: float, minimum: Fraction) -> float:
        if _decimal(edge) > minimum:
            edge = math.nextafter(edge, -math.inf)
        if not math.isfinite(edge) or _decimal(edge) > minimum:
            raise ValueError('geometry cannot be represented in a finite viewBox')
        return edge

    def dimension(edge: float, size: float, maximum: Fraction) -> float:
        # A flat axis still needs a positive dimension without padding.
        size = max(size, math.ulp(0.0))
        required = maximum - _decimal(edge)
        if _decimal(size) < required:
            try:
                size = max(size, float(required))
            except OverflowError as exc:
                raise ValueError('geometry cannot be represented in a finite viewBox') from exc
            if math.isfinite(size) and _decimal(size) < required:
                size = math.nextafter(size, math.inf)
        if not math.isfinite(size) or _decimal(size) < required:
            raise ValueError('geometry cannot be represented in a finite viewBox')
        return size

    def viewbox_values(padding: float) -> tuple[float, float, float, float]:
        left, top = base_left - padding, base_top - padding
        width, height = base_width + 2 * padding, base_height + 2 * padding
        if not all(math.isfinite(v) for v in (left, top, width, height)):
            raise ValueError('geometry cannot be represented in a finite viewBox')
        left, top = lower(left, xmin), lower(top, ymin)
        return left, top, dimension(left, width, xmax), dimension(top, height, ymax)

    try:
        values = viewbox_values(padding)
    except ValueError:
        values = viewbox_values(0.0)
    viewbox = ' '.join(_fmt(v) for v in values)
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewbox}" '
           f'preserveAspectRatio="xMidYMid meet" role="img">\n'
           f'<title>{_title(title)}</title>\n' + '\n'.join(shapes) + '\n</svg>\n')
    return SVGArtifact(svg=svg, sha256=sha256(svg.encode('utf-8')).hexdigest())


def render_circle_packing_svg(circles: Iterable[Iterable[Real]], *, title: str = 'Circle packing') -> SVGArtifact:
    shapes: list[str] = []
    bounds: list[tuple[Fraction, Fraction]] = []
    seen: _Seen = {}
    for circle in circles:
        x, y, radius = _row(circle, 3, seen)
        if radius < 0:
            raise ValueError('radius must be nonnegative')
        dx, dy, dr = map(_decimal, (x, y, radius))
        bounds.extend(((dx - dr, dy - dr), (dx + dr, dy + dr)))
        shapes.append(f'<circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="{_fmt(radius)}" fill="none" stroke="black" vector-effect="non-scaling-stroke"/>')
    return _artifact(shapes, bounds, title)


def render_point_set_svg(points: Iterable[Iterable[Real]], *, title: str = 'Point set') -> SVGArtifact:
    seen: _Seen = {}
    coords = [_row(point, 2, seen) for point in points]
    if not coords:
        raise ValueError('construction must not be empty')
    xs, ys = zip(*coords)
    span = max(max(xs) - min(xs), max(ys) - min(ys))
    if not math.isfinite(span):
        raise ValueError('geometry is too large to render')
    radius = span * 0.01 if span else 0.01
    if radius == 0:
        raise ValueError('point radius is too small to render')
    shapes = [f'<circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="{_fmt(radius)}" fill="black"/>'
              for x, y in coords]
    dr = _decimal(radius)
    bounds = []
    for x, y in coords:
        dx, dy = _decimal(x), _decimal(y)
        bounds.extend(((dx - dr, dy - dr), (dx + dr, dy + dr)))
    return _artifact(shapes, bounds, title)


def render_hexagon_packing_svg(hexagons: Iterable[Iterable[Iterable[Real]]], *, title: str = 'Hexagon packing') -> SVGArtifact:
    shapes: list[str] = []
    bounds: list[tuple[Fraction, Fraction]] = []
    seen: _Seen = {}
    for hexagon in hexagons:
        vertices = [_row(point, 2, seen) for point in hexagon]
        if len(vertices) != 6:
            raise ValueError('hexagons must have six vertices')
        bounds.extend((_decimal(x), _decimal(y)) for x, y in vertices)
        points = ' '.join(f'{_fmt(x)},{_fmt(y)}' for x, y in vertices)
        shapes.append(f'<polygon points="{points}" fill="none" stroke="black" vector-effect="non-scaling-stroke"/>')
    return _artifact(shapes, bounds, title)


def render_step_function_svg(bins: Iterable[Iterable[Real]], *, title: str = 'Step function') -> SVGArtifact:
    try:
        original = [tuple(step) for step in bins]
    except TypeError as exc:
        raise ValueError('invalid construction data') from exc
    seen: _Seen = {}
    steps = [_row(step, 3, seen) for step in original]
    shapes: list[str] = []
    bounds: list[tuple[Fraction, Fraction]] = []
    for index, (start, end, height) in enumerate(steps):
        if (end <= start or _exact(original[index][1]) <= _exact(original[index][0])
                or (index and (start != steps[index - 1][1]
                               or _exact(original[index][0]) != _exact(original[index - 1][1])))):
            raise ValueError('step bins must be contiguous and increasing')
        path = f'M {_fmt(start)} {_fmt(height)} H {_fmt(end)}'
        if index + 1 < len(steps):
            path += f' V {_fmt(steps[index + 1][2])}'
        shapes.append(f'<path d="{path}" fill="none" stroke="black" vector-effect="non-scaling-stroke"/>')
        bounds.extend(((_decimal(start), _decimal(height)), (_decimal(end), _decimal(height))))
    return _artifact(shapes, bounds, title)
