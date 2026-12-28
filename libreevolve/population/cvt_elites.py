"""Evaluator-supplied behavioral descriptors and CVT-MAP-Elites tessellation.

An evaluator may return an explicit behavioral descriptor vector ``b(x)``
alongside its metrics. :class:`DescriptorSpace` declares the descriptor names
and their finite ``(lo, hi)`` bounds; :meth:`DescriptorSpace.validate` accepts
only declared, finite, in-bounds values and never clamps.

:class:`CVTArchive` bins those vectors with a Centroidal Voronoi Tessellation
(Vassiliades et al., CVT-MAP-Elites): centroids come from seeded k-means over
uniform samples of the normalized descriptor cube, are generated exactly once
when the archive is built and are read only afterwards. A program's cell is
the nearest centroid to the descriptor vector recorded when it was inserted,
so cell coordinates never drift as the archive grows (unlike the TF-IDF
``diversity`` axis of :class:`~libreevolve.population.map_elites.MAPElites`,
which remains the default archive).
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from libreevolve.population.map_elites import (
    _fitness_rejection_reason,
    _is_finite_real,
    _selection_key,
    _selection_score,
)
from libreevolve.population.program import (
    Program,
    validate_program_identity,
    validate_program_metrics,
)
from libreevolve.population.sampling import validate_exclude_ids, validate_sample_count

DESCRIPTOR_SPACE_SCHEMA = "libreevolve.descriptor_space.v1"
CVT_ARCHIVE_SCHEMA = "libreevolve.cvt_archive.v1"
CVT_CENTROID_ALGORITHM = "seeded_uniform_samples_lloyd_kmeans.v1"
EVALUATION_DESCRIPTORS_KEY = "descriptors"
"""Key of the validated descriptor mapping in ``EvaluationResult.metadata``."""

MAX_DESCRIPTOR_DIMENSIONS = 64
MAX_CVT_CENTROIDS = 10_000
MAX_CVT_SAMPLES = 200_000
_DEFAULT_SAMPLES_PER_CENTROID = 25
_MIN_DEFAULT_SAMPLES = 1_000
_DISTANCE_CHUNK_ROWS = 4_096
_CENTROID_DIGEST_DECIMALS = 12

DESCRIPTOR_VALIDATION_REASONS = frozenset(
    {
        "invalid_descriptors",
        "undeclared_descriptors",
        "missing_declared_descriptors",
        "invalid_descriptor_type",
        "nonfinite_descriptor",
        "descriptor_out_of_bounds",
    }
)


class DescriptorValidationError(ValueError):
    """A typed rejection of an evaluator-supplied descriptor vector."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in DESCRIPTOR_VALIDATION_REASONS:
            raise ValueError(f"unknown descriptor validation reason: {reason!r}")
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class DescriptorAxis:
    """One declared descriptor dimension with finite, increasing bounds."""

    name: str
    lo: float
    hi: float

    def __post_init__(self) -> None:
        if not _is_safe_descriptor_name(self.name):
            raise ValueError(
                f"descriptor axis name must be a manifest-safe identifier: {self.name!r}"
            )
        lo = _finite_bound(self.name, self.lo)
        hi = _finite_bound(self.name, self.hi)
        if lo >= hi:
            raise ValueError(f"descriptor axis {self.name!r} bounds must be strictly increasing")
        if not math.isfinite(hi - lo):
            raise ValueError(f"descriptor axis {self.name!r} bound span must be finite")
        object.__setattr__(self, "lo", lo)
        object.__setattr__(self, "hi", hi)

    def to_dict(self) -> dict:
        return {"name": self.name, "bounds": [self.lo, self.hi]}


@dataclass(frozen=True)
class DescriptorSpace:
    """Ordered, declared behavioral descriptor dimensions."""

    axes: tuple[DescriptorAxis, ...]

    def __post_init__(self) -> None:
        axes = tuple(self.axes) if isinstance(self.axes, (list, tuple)) else None
        if not axes:
            raise ValueError("descriptor space must declare at least one axis")
        if len(axes) > MAX_DESCRIPTOR_DIMENSIONS:
            raise ValueError(
                f"descriptor space supports at most {MAX_DESCRIPTOR_DIMENSIONS} axes"
            )
        names: set[str] = set()
        for index, axis in enumerate(axes):
            if not isinstance(axis, DescriptorAxis):
                raise ValueError(f"descriptor space axes[{index}] must be a DescriptorAxis")
            if axis.name in names:
                raise ValueError(f"descriptor space axis {axis.name!r} is declared twice")
            names.add(axis.name)
        object.__setattr__(self, "axes", axes)

    @classmethod
    def from_config(cls, value: object) -> "DescriptorSpace":
        """Build from ``{name: [lo, hi]}`` or ``[{"name", "bounds"}]`` declarations.

        Mapping declarations keep their insertion order, which fixes the
        vector order used by positional descriptor lists.
        """
        if isinstance(value, DescriptorSpace):
            return value
        axes: list[DescriptorAxis] = []
        if isinstance(value, Mapping):
            for name, bounds in value.items():
                axes.append(_axis_from_bounds(name, bounds))
        elif isinstance(value, (list, tuple)):
            for index, record in enumerate(value):
                if not isinstance(record, Mapping) or set(record) != {"name", "bounds"}:
                    raise ValueError(
                        f"descriptor space entry [{index}] must be an object with "
                        "exactly 'name' and 'bounds'"
                    )
                axes.append(_axis_from_bounds(record["name"], record["bounds"]))
        else:
            raise ValueError("descriptor space must be a mapping or a list of axis records")
        return cls(tuple(axes))

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(axis.name for axis in self.axes)

    @property
    def dimensions(self) -> int:
        return len(self.axes)

    def validate(self, raw: object) -> dict[str, float]:
        """Return declared descriptors as ``{name: float}`` in axis order.

        ``raw`` is either a mapping naming every declared axis or a sequence
        of numbers in declared axis order. Extra or missing names, booleans,
        non-numbers, nonfinite values and out-of-bounds values raise
        :class:`DescriptorValidationError`; nothing is clamped.
        """
        if isinstance(raw, Mapping):
            non_string = sorted({type(key).__name__ for key in raw if not isinstance(key, str)})
            if non_string:
                raise DescriptorValidationError(
                    "invalid_descriptors",
                    "descriptor names must be strings; non_string_key_types="
                    + ",".join(non_string),
                )
            declared = set(self.names)
            undeclared = sorted(set(raw) - declared)
            if undeclared:
                raise DescriptorValidationError(
                    "undeclared_descriptors",
                    f"evaluator descriptors included undeclared names: {undeclared}",
                )
            missing = [name for name in self.names if name not in raw]
            if missing:
                raise DescriptorValidationError(
                    "missing_declared_descriptors",
                    f"evaluator descriptors missing declared names: {missing}",
                )
            values = [raw[name] for name in self.names]
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            if len(raw) != self.dimensions:
                raise DescriptorValidationError(
                    "missing_declared_descriptors"
                    if len(raw) < self.dimensions
                    else "undeclared_descriptors",
                    f"evaluator descriptor vector has {len(raw)} values; "
                    f"{self.dimensions} are declared",
                )
            values = list(raw)
        else:
            raise DescriptorValidationError(
                "invalid_descriptors",
                "evaluator descriptors must be a mapping or a list of numbers, got "
                f"{type(raw).__name__}",
            )
        validated: dict[str, float] = {}
        for axis, value in zip(self.axes, values):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DescriptorValidationError(
                    "invalid_descriptor_type",
                    f"descriptor {axis.name!r} must be numeric, got {type(value).__name__}",
                )
            try:
                number = float(value)
            except OverflowError:
                number = math.inf
            if not math.isfinite(number):
                raise DescriptorValidationError(
                    "nonfinite_descriptor", f"descriptor {axis.name!r} must be finite"
                )
            if not axis.lo <= number <= axis.hi:
                raise DescriptorValidationError(
                    "descriptor_out_of_bounds",
                    f"descriptor {axis.name!r}={number!r} is outside declared bounds "
                    f"[{axis.lo!r}, {axis.hi!r}]",
                )
            validated[axis.name] = number
        return validated

    def normalize(self, descriptors: Mapping[str, float]) -> np.ndarray:
        """Map validated descriptors onto the unit cube ``[0, 1]^d``."""
        return np.array(
            [
                (float(descriptors[axis.name]) - axis.lo) / (axis.hi - axis.lo)
                for axis in self.axes
            ],
            dtype=np.float64,
        )

    def to_dict(self) -> dict:
        return {
            "schema": DESCRIPTOR_SPACE_SCHEMA,
            "axes": [axis.to_dict() for axis in self.axes],
        }


def generate_cvt_centroids(
    dimensions: int,
    n_centroids: int,
    *,
    seed: int,
    samples: int | None = None,
    iterations: int = 50,
) -> np.ndarray:
    """Seeded k-means (Lloyd) centroids of uniform samples in ``[0, 1]^d``.

    The result depends only on the arguments: a local
    ``numpy.random.default_rng(seed)`` draws the samples and the initial
    centroids, assignment ties go to the lowest centroid index, and an empty
    cluster keeps its previous centroid. No process-global random state is
    read or written.
    """
    dimensions = _bounded_int("CVT dimensions", dimensions, 1, MAX_DESCRIPTOR_DIMENSIONS)
    n_centroids = _bounded_int("CVT n_centroids", n_centroids, 1, MAX_CVT_CENTROIDS)
    seed = _bounded_int("CVT seed", seed, 0, 2**63 - 1)
    iterations = _bounded_int("CVT iterations", iterations, 0, 1_000)
    if samples is None:
        samples = min(
            MAX_CVT_SAMPLES,
            max(_MIN_DEFAULT_SAMPLES, n_centroids * _DEFAULT_SAMPLES_PER_CENTROID),
        )
    samples = _bounded_int("CVT samples", samples, n_centroids, MAX_CVT_SAMPLES)
    rng = np.random.default_rng(seed)
    points = rng.random((samples, dimensions))
    centroids = points[rng.choice(samples, size=n_centroids, replace=False)].copy()
    for _ in range(iterations):
        labels = _nearest_rows(points, centroids)
        sums = np.zeros_like(centroids)
        np.add.at(sums, labels, points)
        counts = np.bincount(labels, minlength=n_centroids)
        updated = centroids.copy()
        filled = counts > 0
        updated[filled] = sums[filled] / counts[filled, None]
        if np.array_equal(updated, centroids):
            break
        centroids = updated
    centroids.setflags(write=False)
    return centroids


def cvt_centroid_digest(centroids: np.ndarray) -> str:
    """Stable SHA-256 of centroids rounded to 12 decimals, for snapshots."""
    rounded = np.round(np.asarray(centroids, dtype=np.float64), _CENTROID_DIGEST_DECIMALS)
    payload = json.dumps(
        {"shape": list(rounded.shape), "values": rounded.ravel().tolist()},
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def program_evaluation_descriptors(program: Program) -> object:
    """Raw descriptors the evaluator recorded for ``program``, or ``None``."""
    metadata = program.evaluation.get("metadata") if isinstance(program.evaluation, dict) else None
    if isinstance(metadata, Mapping):
        return metadata.get(EVALUATION_DESCRIPTORS_KEY)
    return None


class CVTArchive:
    """CVT-MAP-Elites archive over evaluator-supplied descriptors.

    Each centroid is one cell holding the program with the best scalar
    selection key (``metadata.selection_score`` then ``fitness``), the same
    replacement order as the scalar :class:`MAPElites` policy.
    """

    def __init__(
        self,
        descriptor_space: DescriptorSpace | Mapping | Sequence,
        n_centroids: int = 64,
        *,
        seed: int = 0,
        samples: int | None = None,
        iterations: int = 50,
        rng: random.Random | None = None,
    ) -> None:
        self._space = DescriptorSpace.from_config(descriptor_space)
        if rng is not None and not isinstance(rng, random.Random):
            raise ValueError("CVT archive rng must be a random.Random instance")
        self._seed = _bounded_int("CVT seed", seed, 0, 2**63 - 1)
        self._iterations = iterations
        self._centroids = generate_cvt_centroids(
            self._space.dimensions,
            n_centroids,
            seed=self._seed,
            samples=samples,
            iterations=iterations,
        )
        self._samples = samples
        self._centroid_digest = cvt_centroid_digest(self._centroids)
        self._grid: dict[int, Program] = {}
        self._program_descriptors: dict[str, dict[str, float]] = {}
        self._program_cells: dict[str, int] = {}
        self._rng = rng if rng is not None else random.Random(self._seed)

    @property
    def descriptor_space(self) -> DescriptorSpace:
        return self._space

    @property
    def centroids(self) -> np.ndarray:
        """Read-only ``(n_centroids, dimensions)`` array in normalized space."""
        return self._centroids

    @property
    def n_centroids(self) -> int:
        return int(self._centroids.shape[0])

    @property
    def centroid_digest(self) -> str:
        return self._centroid_digest

    def cell_for(self, descriptors: object) -> int:
        """Nearest-centroid cell of a raw or validated descriptor vector."""
        validated = self._space.validate(descriptors)
        point = self._space.normalize(validated)[None, :]
        return int(_nearest_rows(point, self._centroids)[0])

    def insertion_descriptors(self, program_id: str) -> dict[str, float] | None:
        """Descriptors recorded when ``program_id`` was inserted."""
        recorded = self._program_descriptors.get(program_id)
        return dict(recorded) if recorded is not None else None

    def insertion_cell(self, program_id: str) -> int | None:
        return self._program_cells.get(program_id)

    def add(self, program: Program) -> dict:
        """Try to place ``program``; return an admission event, never raise on data."""
        validate_program_identity(program.id, program.parent_id, program.lineage)
        evaluation = program.evaluation if isinstance(program.evaluation, dict) else {}
        event: dict = {
            "program_id": program.id,
            "admitted": False,
            "reason": "invalid_evaluation",
            "evaluation_is_valid": evaluation.get("is_valid") is True,
            "cell": None,
            "descriptors": {},
            "previous_occupant_id": None,
            "cell_replaced": False,
            "entered_cell": False,
            "sampling_eligible": False,
            "selection_score": None,
            "descriptor_error": None,
        }
        selection_score = _selection_score(program)
        if math.isfinite(selection_score):
            event["selection_score"] = selection_score
        if event["evaluation_is_valid"] is not True:
            return event
        program.metrics = validate_program_metrics(program.metrics)
        if not _is_finite_real(program.fitness):
            event["reason"] = _fitness_rejection_reason(program.fitness)
            return event
        if not math.isfinite(selection_score):
            event["reason"] = "non_finite_fitness"
            return event
        raw = program_evaluation_descriptors(program)
        if raw is None:
            event["reason"] = "missing_descriptors"
            return event
        try:
            descriptors = self._space.validate(raw)
        except DescriptorValidationError as exc:
            event["reason"] = exc.reason
            event["descriptor_error"] = str(exc)[:500]
            return event
        cell = int(
            _nearest_rows(self._space.normalize(descriptors)[None, :], self._centroids)[0]
        )
        event["cell"] = cell
        event["descriptors"] = dict(descriptors)
        occupant = self._grid.get(cell)
        event["previous_occupant_id"] = occupant.id if occupant is not None else None
        recorded_cell = self._program_cells.get(program.id)
        if recorded_cell is not None:
            recorded_occupant = self._grid.get(recorded_cell)
            if recorded_occupant is not None and recorded_occupant.id == program.id:
                event["reason"] = "duplicate_program_id"
                return event
        self._program_descriptors[program.id] = dict(descriptors)
        self._program_cells[program.id] = cell
        if occupant is None or _selection_key(program) > _selection_key(occupant):
            self._grid[cell] = program
            event["entered_cell"] = True
            event["cell_replaced"] = occupant is not None
            event["reason"] = "cell_replaced" if occupant is not None else "empty_cell"
        else:
            event["reason"] = "not_improving_cell"
        event["admitted"] = event["entered_cell"]
        event["sampling_eligible"] = event["entered_cell"]
        return event

    def best(self) -> Program | None:
        if not self._grid:
            return None
        return max(self._grid.values(), key=_selection_key)

    def occupied_cells(self) -> list[Program]:
        return [self._grid[cell] for cell in sorted(self._grid)]

    def coverage(self) -> float:
        return len(self._grid) / self.n_centroids

    def sample_diverse(self, k: int, exclude_ids: set[str] | None = None) -> list[Program]:
        k = validate_sample_count(k, "CVT archive sample count")
        exclude = validate_exclude_ids(exclude_ids, "CVT archive exclude_ids")
        pool = [p for p in self.occupied_cells() if p.id not in exclude]
        return self._rng.sample(pool, min(k, len(pool))) if pool else []

    def state_snapshot(self) -> dict:
        return {
            "schema": CVT_ARCHIVE_SCHEMA,
            "descriptor_space": self._space.to_dict(),
            "centroids": {
                "algorithm": CVT_CENTROID_ALGORITHM,
                "seed": self._seed,
                "n_centroids": self.n_centroids,
                "samples": self._samples,
                "iterations": self._iterations,
                "sha256": self._centroid_digest,
            },
            "cells": [
                {
                    "cell": cell,
                    "program_id": self._grid[cell].id,
                    "descriptors": dict(self._program_descriptors[self._grid[cell].id]),
                }
                for cell in sorted(self._grid)
            ],
        }

    def restore_state_snapshot(
        self, snapshot: object, programs_by_id: Mapping[str, Program]
    ) -> None:
        """Restore occupied cells from :meth:`state_snapshot` output.

        The snapshot must describe the same descriptor space and centroid
        configuration and digest; recorded descriptors are re-validated and
        must map to the recorded cell.
        """
        if not isinstance(snapshot, Mapping) or snapshot.get("schema") != CVT_ARCHIVE_SCHEMA:
            raise ValueError("CVT archive snapshot schema is unsupported")
        space = snapshot.get("descriptor_space")
        try:
            if not isinstance(space, Mapping) or set(space) != {"schema", "axes"}:
                raise ValueError("invalid descriptor space shape")
            axes = space["axes"]
            if not isinstance(axes, list):
                raise ValueError("axes must be a list")
            for axis in axes:
                if not isinstance(axis, Mapping) or set(axis) != {"name", "bounds"}:
                    raise ValueError("invalid axis shape")
                if not isinstance(axis["bounds"], list):
                    raise ValueError("axis bounds must be a list")
            DescriptorSpace.from_config(axes)
        except ValueError as exc:
            raise ValueError(f"CVT archive snapshot descriptor_space is invalid: {exc}") from exc
        if space != self._space.to_dict():
            raise ValueError("CVT archive snapshot descriptor_space must match archive")
        centroids = snapshot.get("centroids")
        expected = self.state_snapshot()["centroids"]
        try:
            if not isinstance(centroids, Mapping) or set(centroids) != set(expected):
                raise ValueError("invalid centroid settings shape")
            if not isinstance(centroids["algorithm"], str) or not isinstance(
                centroids["sha256"], str
            ):
                raise ValueError("algorithm and digest must be strings")
            _bounded_int("CVT seed", centroids["seed"], 0, 2**63 - 1)
            count = _bounded_int("CVT n_centroids", centroids["n_centroids"], 1, MAX_CVT_CENTROIDS)
            _bounded_int("CVT iterations", centroids["iterations"], 0, 1_000)
            if centroids["samples"] is not None:
                _bounded_int("CVT samples", centroids["samples"], count, MAX_CVT_SAMPLES)
        except ValueError as exc:
            raise ValueError(f"CVT archive snapshot centroids are invalid: {exc}") from exc
        if centroids != expected:
            raise ValueError("CVT archive snapshot centroids must match archive")
        cells = snapshot.get("cells")
        if not isinstance(cells, list):
            raise ValueError("CVT archive snapshot cells must be a list")
        grid: dict[int, Program] = {}
        program_descriptors: dict[str, dict[str, float]] = {}
        program_cells: dict[str, int] = {}
        for index, record in enumerate(cells):
            label = f"CVT archive snapshot cells[{index}]"
            if not isinstance(record, Mapping) or set(record) != {
                "cell",
                "program_id",
                "descriptors",
            }:
                raise ValueError(f"{label} must have exactly cell, program_id, descriptors")
            cell = record["cell"]
            if isinstance(cell, bool) or not isinstance(cell, int) or not (
                0 <= cell < self.n_centroids
            ):
                raise ValueError(f"{label}.cell is out of range")
            if cell in grid:
                raise ValueError(f"{label}.cell is duplicated")
            program_id = record["program_id"]
            try:
                validate_program_identity(program_id)
            except ValueError as exc:
                raise ValueError(f"{label}.program_id is invalid: {exc}") from exc
            if program_id in program_cells:
                raise ValueError(f"{label}.program_id is duplicated")
            program = programs_by_id.get(program_id)
            if program is None:
                raise ValueError(f"{label}.program_id is unknown")
            if not isinstance(program, Program) or program.id != program_id:
                raise ValueError(f"{label}.program_id does not match the mapped Program")
            try:
                descriptors = self._space.validate(record["descriptors"])
            except DescriptorValidationError as exc:
                raise ValueError(f"{label}.descriptors are invalid: {exc}") from exc
            if self.cell_for(descriptors) != cell:
                raise ValueError(f"{label}.descriptors do not map to the recorded cell")
            grid[cell] = program
            program_descriptors[program.id] = descriptors
            program_cells[program.id] = cell
        self._grid = grid
        self._program_descriptors = program_descriptors
        self._program_cells = program_cells


def _nearest_rows(points: np.ndarray, centroids: np.ndarray) -> np.ndarray:
    """Index of the nearest centroid for each row; ties go to the lowest index."""
    labels = np.empty(points.shape[0], dtype=np.intp)
    centroid_sq = np.einsum("ij,ij->i", centroids, centroids)
    for start in range(0, points.shape[0], _DISTANCE_CHUNK_ROWS):
        chunk = points[start : start + _DISTANCE_CHUNK_ROWS]
        # Squared distance minus the per-row constant |x|^2.
        distances = centroid_sq[None, :] - 2.0 * (chunk @ centroids.T)
        labels[start : start + chunk.shape[0]] = np.argmin(distances, axis=1)
    return labels


def _axis_from_bounds(name: object, bounds: object) -> DescriptorAxis:
    if not isinstance(name, str):
        raise ValueError("descriptor axis name must be a string")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise ValueError(f"descriptor axis {name!r} bounds must be a (lo, hi) pair")
    return DescriptorAxis(name, bounds[0], bounds[1])


def _finite_bound(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"descriptor axis {name!r} bounds must be finite numbers")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"descriptor axis {name!r} bounds must be finite numbers")
    return number


def _is_safe_descriptor_name(name: object) -> bool:
    if not isinstance(name, str) or not name:
        return False
    try:
        validate_program_metrics({name: 0.0})
    except ValueError:
        return False
    return True


def _bounded_int(label: str, value: object, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return value
