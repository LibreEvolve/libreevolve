"""Exact checks for finite van der Waerden colorings.

Colors are integers in ``range(colors)`` and the sequence gives the colors of
1 through ``length``, in order. The supported instances are (2, 4), (2, 5),
(3, 3), and (2, 3), the latter for checking the classical eight-term witness.
The checker accepts prefixes of any positive length; it does not search for
colorings or establish bounds on van der Waerden numbers.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ColoringVerification:
    """A verified length or the first monochromatic (start, step, color).

    Starts are one-based. Violations are ordered by increasing positive step,
    then increasing start. A rejected coloring has no verified length.
    """

    valid: bool
    length: int | None
    progression: tuple[int, int, int] | None


def verify_coloring(
    coloring: list[int] | tuple[int, ...], colors: int, k: int, length: int
) -> ColoringVerification:
    """Check a complete coloring of 1..length, raising ValueError if malformed."""
    if type(colors) is not int or type(k) is not int or (colors, k) not in {
        (2, 3), (2, 4), (2, 5), (3, 3)
    }:
        raise ValueError("unsupported coloring instance")
    if type(length) is not int or length < 1:
        raise ValueError("length must be a positive integer")
    if not isinstance(coloring, (list, tuple)) or len(coloring) != length:
        raise ValueError("coloring must contain exactly length colors")
    if any(type(color) is not int or not 0 <= color < colors for color in coloring):
        raise ValueError("colors must be integers in the specified alphabet")

    for step in range(1, (length - 1) // (k - 1) + 1):
        for index in range(length - (k - 1) * step):
            color = coloring[index]
            if all(coloring[index + offset * step] == color for offset in range(1, k)):
                return ColoringVerification(False, None, (index + 1, step, color))
    return ColoringVerification(True, length, None)
