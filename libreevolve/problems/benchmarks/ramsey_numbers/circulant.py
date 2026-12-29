"""Deterministic, bounded circulant colorings for Ramsey searches."""

from collections.abc import Iterable, Iterator
from itertools import combinations

from .validate import MAX_VERTICES

MAX_DISTANCE_CHOICES = 256


def circulant_coloring(
    vertex_count: int, red_distances: Iterable[int]
) -> list[list[int]]:
    """Build a symmetric zero-diagonal coloring from red modular distances.

    Distances use residues in ``1..vertex_count-1``. Each distance must be
    paired with its additive inverse modulo the vertex count. Booleans and
    non-integers are rejected, as are vertex counts outside verifier bounds.
    """
    if type(vertex_count) is not int or not 1 <= vertex_count <= MAX_VERTICES:
        raise ValueError("vertex_count must be an integer from 1 to 64")
    try:
        iterator = iter(red_distances)
    except TypeError as exc:
        raise ValueError("red_distances must be an iterable of distances") from exc
    selected: set[int] = set()
    for distance in iterator:
        if type(distance) is not int:
            raise ValueError("distances must be exact integers")
        if not 1 <= distance < vertex_count:
            raise ValueError("distances must be residues from 1 to vertex_count - 1")
        if distance in selected:
            raise ValueError("distances must not contain duplicates")
        selected.add(distance)
    if any(
        (vertex_count - distance) % vertex_count not in selected
        for distance in selected
    ):
        raise ValueError("red distances must be inverse-distance symmetric")
    return [
        [
            int(i != j and (i - j) % vertex_count in selected)
            for j in range(vertex_count)
        ]
        for i in range(vertex_count)
    ]


def iter_symmetric_distance_choices(
    vertex_count: int, *, max_choices: int = 256
) -> Iterator[tuple[int, ...]]:
    """Yield up to 256 distinct symmetric red distance sets.

    Choices are ordered by subset size and lexicographically over inverse
    distance classes. The even midpoint is a singleton class and appears once.
    This bound limits emitted candidates; it does not promise witness quality.
    """
    if type(vertex_count) is not int or not 1 <= vertex_count <= MAX_VERTICES:
        raise ValueError("vertex_count must be an integer from 1 to 64")
    if type(max_choices) is not int or not 0 <= max_choices <= MAX_DISTANCE_CHOICES:
        raise ValueError("max_choices must be an integer from 0 to 256")
    if max_choices == 0:
        return
    classes: list[tuple[int, ...]] = []
    seen: set[int] = set()
    for distance in range(1, vertex_count):
        if distance in seen:
            continue
        inverse = (vertex_count - distance) % vertex_count
        group = (distance,) if inverse == distance else tuple(sorted((distance, inverse)))
        classes.append(group)
        seen.update(group)
    emitted = 0
    for count in range(len(classes) + 1):
        for chosen in combinations(classes, count):
            yield tuple(sorted(distance for group in chosen for distance in group))
            emitted += 1
            if emitted >= max_choices:
                return
