from __future__ import annotations
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import inf, isfinite
from numbers import Real
import re
import unicodedata
from uuid import uuid4
from libreevolve.core.candidate import CandidateWorkspace, validate_workspace_evolve_blocks
from libreevolve.core.redaction import redact_sensitive_text

_METRIC_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}")
_UNEVALUATED_FITNESS = object()

# Program identifier schemes. Seeded runs give every candidate a
# content-addressed id, so identical inputs replay to identical ids. ``Program``
# still defaults to a random UUID4 hex id for ad hoc construction, and saved
# runs written before content addressing keep their UUID4 ids readable.
PROGRAM_ID_SCHEME_SEED = "candidate_seed_sha256_v1"
PROGRAM_ID_SCHEME_GENERATED = "candidate_generated_sha256_v1"
PROGRAM_ID_SCHEME_LEGACY_UUID4 = "legacy_uuid4_hex"
PROGRAM_ID_SCHEME_OPAQUE = "opaque"
CONTENT_ADDRESSED_PROGRAM_ID_SCHEMES = frozenset(
    {PROGRAM_ID_SCHEME_SEED, PROGRAM_ID_SCHEME_GENERATED}
)
ID_DIGEST_HEX_CHARS = 16
_SEED_CANDIDATE_ID_RE = re.compile(r"candidate-seed-(0|[1-9][0-9]*)-[0-9a-f]{16}")
_GENERATED_CANDIDATE_ID_RE = re.compile(
    r"candidate-gen-(0|[1-9][0-9]*)-(0|[1-9][0-9]*)-p(0|[1-9][0-9]*)-[0-9a-f]{16}"
)
LEGACY_UUID4_HEX_RE = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")

@dataclass
class Program:
    id:         str           = field(default_factory=lambda: uuid4().hex)
    code:       str           = ""
    fitness:    float         = field(default=_UNEVALUATED_FITNESS)
    generation: int           = 0
    parent_id:  str | None    = None
    lineage:    list[str]     = field(default_factory=list)
    metadata:   dict          = field(default_factory=dict)
    metrics:    dict[str, float | bool | str | int] = field(default_factory=dict)
    evaluation: dict          = field(default_factory=dict)
    files:      dict[str, str] = field(default_factory=dict)
    primary_file: str          = "main.py"
    allowed_reserved_paths: frozenset[str] = field(default_factory=frozenset)
    static_files: tuple[dict[str, str | int], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        validate_program_identity(self.id, self.parent_id, self.lineage)
        if self.fitness is _UNEVALUATED_FITNESS:
            self.fitness = -inf
        elif isinstance(self.fitness, bool) or not isinstance(self.fitness, Real):
            raise ValueError("Program fitness must be numeric")
        elif not isfinite(self.fitness):
            raise ValueError("Program fitness must be finite when provided")
        else:
            self.fitness = float(self.fitness)
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise ValueError("Program generation must be a non-negative integer")
        self.metrics = validate_program_metrics(self.metrics)
        self.metadata = validate_program_metadata(self.metadata)
        self.evaluation = validate_program_evaluation(self.evaluation)
        if self.files:
            ws = CandidateWorkspace(
                self.files,
                self.primary_file,
                allowed_reserved_paths=self.allowed_reserved_paths,
                static_files=self.static_files,
            )
        elif self.code and not self.files:
            ws = CandidateWorkspace(
                {self.primary_file: self.code},
                self.primary_file,
                allowed_reserved_paths=self.allowed_reserved_paths,
                static_files=self.static_files,
            )
        else:
            ws = CandidateWorkspace(
                {},
                self.primary_file,
                allowed_reserved_paths=self.allowed_reserved_paths,
                static_files=self.static_files,
            )
        marker_error = validate_workspace_evolve_blocks(ws.files)
        if marker_error is not None:
            raise ValueError(f"Malformed evolve-block markers: {marker_error}")
        self.files = dict(ws.files)
        self.primary_file = ws.primary_file
        self.allowed_reserved_paths = ws.allowed_reserved_paths
        self.static_files = ws.static_files
        self.code = ws.code

    def workspace(self) -> CandidateWorkspace:
        if self.files:
            return CandidateWorkspace(
                self.files,
                self.primary_file,
                allowed_reserved_paths=self.allowed_reserved_paths,
                static_files=self.static_files,
            )
        return CandidateWorkspace(
            {self.primary_file: self.code},
            self.primary_file,
            allowed_reserved_paths=self.allowed_reserved_paths,
            static_files=self.static_files,
        )


def validate_program_metrics(metrics: object) -> dict[str, float | bool | int]:
    if not isinstance(metrics, dict):
        raise ValueError("Program metrics must be a dictionary")
    normalized: dict[str, float | bool | int] = {}
    for name, value in metrics.items():
        _validate_metric_name(name)
        if name == "is_valid":
            if not isinstance(value, bool):
                raise ValueError("Program metric 'is_valid' must be boolean")
            normalized[name] = value
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Program metric values must be JSON-native finite numbers")
        if isinstance(value, float) and not isfinite(value):
            raise ValueError("Program metric values must be JSON-native finite numbers")
        normalized[name] = value
    return normalized


def _validate_metric_name(name: object) -> None:
    if not isinstance(name, str) or not name:
        raise ValueError("Program metric names must be non-empty strings")
    if redact_sensitive_text(name) != name:
        raise ValueError("Program metric names must be manifest-safe metric names")
    if _has_control_character(name):
        raise ValueError("Program metric names must be manifest-safe metric names")
    if _METRIC_NAME_RE.fullmatch(name) is None:
        raise ValueError("Program metric names must be manifest-safe metric names")


def validate_program_metadata(metadata: object, label: str = "Program metadata") -> dict:
    value = _validate_program_metadata_value(metadata, label, root=True)
    assert isinstance(value, dict)
    return value


def validate_program_evaluation(evaluation: object) -> dict:
    if not isinstance(evaluation, Mapping):
        raise ValueError("Program evaluation must be a JSON-safe evaluation mapping")
    value = _validate_program_metadata_value(
        evaluation,
        "Program evaluation",
        root=True,
    )
    assert isinstance(value, dict)
    return value


def _validate_program_metadata_value(
    value: object,
    label: str,
    *,
    root: bool = False,
) -> object:
    if isinstance(value, Mapping):
        normalized: dict = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"{label} keys must be non-empty strings")
            if redact_sensitive_text(key) != key:
                raise ValueError(f"{label} keys must be display-safe metadata labels")
            if _has_control_character(key):
                raise ValueError(f"{label} keys must be display-safe metadata labels")
            normalized[key] = _validate_program_metadata_value(item, f"{label}.{key}")
        return normalized
    if root:
        raise ValueError(f"{label} must be a JSON-safe metadata mapping")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if _has_format_control(value):
            raise ValueError(f"{label} must be a display-safe metadata value")
        return redact_sensitive_text(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"{label} must be finite")
        return value
    if isinstance(value, list):
        return [
            _validate_program_metadata_value(item, f"{label}[{index}]")
            for index, item in enumerate(value)
        ]
    raise ValueError(f"{label} must be JSON-safe metadata")


def _has_control_character(value: str) -> bool:
    return any(unicodedata.category(char).startswith("C") for char in value)


def _has_format_control(value: str) -> bool:
    return any(unicodedata.category(char) == "Cf" for char in value)


def validate_program_identity(
    program_id: object,
    parent_id: object | None = None,
    lineage: object | None = None,
) -> None:
    _validate_program_id("Program id", program_id)
    if parent_id is not None:
        _validate_program_id("Program parent_id", parent_id)
    if parent_id == program_id:
        raise ValueError("Program parent_id must not match program id")
    if lineage is None:
        return
    if not isinstance(lineage, list):
        raise ValueError("Program lineage must be a list of manifest-safe identifiers")
    seen: set[str] = set()
    for index, item in enumerate(lineage):
        _validate_program_id(f"Program lineage[{index}]", item)
        assert isinstance(item, str)
        if item == program_id:
            raise ValueError("Program lineage must not contain the program id")
        if item in seen:
            raise ValueError("Program lineage must not contain duplicate ids")
        seen.add(item)
    if parent_id is not None and lineage and lineage[-1] != parent_id:
        raise ValueError("Program lineage tail must match parent_id")


def _id_digest(digest: str) -> str:
    if (
        not isinstance(digest, str)
        or len(digest) < ID_DIGEST_HEX_CHARS
        or re.fullmatch(r"[0-9a-f]+", digest) is None
    ):
        raise ValueError("Program id digest must be lowercase SHA-256 hex")
    return digest[:ID_DIGEST_HEX_CHARS]


def _id_index(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Program id {label} must be a non-negative integer")
    return value


def format_seed_candidate_id(index: int, workspace_sha256: str) -> str:
    """Content-addressed id of seed ``index`` with the given workspace digest."""
    return f"candidate-seed-{_id_index(index, 'seed index')}-{_id_digest(workspace_sha256)}"


def format_generated_candidate_id(
    *,
    generation: int,
    loop_generation_index: int,
    proposal_index: int,
    payload_sha256: str,
) -> str:
    """Content-addressed id of a generated candidate from its identity payload."""
    return (
        f"candidate-gen-{_id_index(generation, 'generation')}"
        f"-{_id_index(loop_generation_index, 'loop generation index')}"
        f"-p{_id_index(proposal_index, 'proposal index')}"
        f"-{_id_digest(payload_sha256)}"
    )


def program_id_scheme(program_id: object) -> str:
    """Classify a program id: content-addressed, legacy UUID4 hex, or opaque."""
    if not isinstance(program_id, str):
        return PROGRAM_ID_SCHEME_OPAQUE
    if _SEED_CANDIDATE_ID_RE.fullmatch(program_id):
        return PROGRAM_ID_SCHEME_SEED
    if _GENERATED_CANDIDATE_ID_RE.fullmatch(program_id):
        return PROGRAM_ID_SCHEME_GENERATED
    if LEGACY_UUID4_HEX_RE.fullmatch(program_id):
        return PROGRAM_ID_SCHEME_LEGACY_UUID4
    return PROGRAM_ID_SCHEME_OPAQUE


def _validate_program_id(label: str, value: object) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a manifest-safe identifier")
    if redact_sensitive_text(value) != value:
        raise ValueError(f"{label} must be a manifest-safe identifier")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None:
        raise ValueError(f"{label} must be a manifest-safe identifier")


OBJECTIVE_SCORE_VECTOR_POLICY = "finite_raw_objective_vector_v1"
OBJECTIVE_SCORE_DIRECTIONS: tuple[str, ...] = ("maximize", "minimize")
_OBJECTIVE_SCORE_RECORD_FIELDS = frozenset({"policy", "metric_order", "objectives"})
_OBJECTIVE_SCORE_ENTRY_FIELDS = frozenset(
    {"name", "direction", "value", "bounds", "normalized", "clamped"}
)


def _finite_objective_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


@dataclass(frozen=True)
class ObjectiveScore:
    """One evaluator objective with its raw finite value and declared polarity.

    ``value`` is the evaluator's value as reported, never clamped. ``normalized``
    is the clamped ``[0, 1]`` maximization score used by scalar selection; it is
    derived, so out-of-bounds values keep their full magnitude in ``value``.
    """

    name: str
    direction: str
    value: float
    bounds: tuple[float, float]

    def __post_init__(self) -> None:
        _validate_metric_name(self.name)
        if self.name == "is_valid":
            raise ValueError("objective name 'is_valid' is reserved for evaluator validity")
        if self.direction not in OBJECTIVE_SCORE_DIRECTIONS:
            raise ValueError(
                f"objective {self.name!r} direction must be 'maximize' or 'minimize'"
            )
        object.__setattr__(
            self,
            "value",
            _finite_objective_number(self.value, f"objective {self.name!r} value"),
        )
        if not isinstance(self.bounds, (tuple, list)) or len(self.bounds) != 2:
            raise ValueError(f"objective {self.name!r} bounds must be a (lo, hi) pair")
        lo = _finite_objective_number(self.bounds[0], f"objective {self.name!r} bounds")
        hi = _finite_objective_number(self.bounds[1], f"objective {self.name!r} bounds")
        if lo >= hi:
            raise ValueError(f"objective {self.name!r} bounds must be strictly increasing")
        object.__setattr__(self, "bounds", (lo, hi))

    @property
    def oriented(self) -> float:
        """The raw value in maximization orientation (minimize objectives negated)."""
        return self.value if self.direction == "maximize" else -self.value

    @property
    def normalized(self) -> float:
        lo, hi = self.bounds
        if self.direction == "minimize":
            score = (hi - self.value) / (hi - lo)
        else:
            score = (self.value - lo) / (hi - lo)
        return max(0.0, min(1.0, score))

    @property
    def clamped(self) -> bool:
        """True when normalization saturated and only ``value`` keeps the magnitude."""
        lo, hi = self.bounds
        return not lo <= self.value <= hi

    def to_record(self) -> dict[str, object]:
        return {
            "name": self.name,
            "direction": self.direction,
            "value": self.value,
            "bounds": [self.bounds[0], self.bounds[1]],
            "normalized": self.normalized,
            "clamped": self.clamped,
        }


@dataclass(frozen=True)
class ObjectiveScoreVector:
    """A complete, ordered vector of finite evaluator objectives.

    Pareto comparisons use the raw values in maximization orientation, so two
    candidates that both saturate a normalized bound still compare by their
    actual evaluator values instead of tying at the clamp.
    """

    scores: tuple[ObjectiveScore, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.scores, tuple) or not self.scores:
            raise ValueError("objective score vector must be a non-empty tuple")
        names: set[str] = set()
        for score in self.scores:
            if not isinstance(score, ObjectiveScore):
                raise ValueError("objective score vector entries must be ObjectiveScore values")
            if score.name in names:
                raise ValueError(f"objective score vector repeats objective {score.name!r}")
            names.add(score.name)

    @classmethod
    def from_metrics(
        cls,
        metrics: Mapping[str, object],
        objectives: Sequence[object],
    ) -> ObjectiveScoreVector:
        """Build a vector from evaluator metrics and declared objectives.

        ``objectives`` holds ``ObjectiveSpec`` values or normalized metric
        schema mappings (``name``, ``direction``, ``bounds``), in vector order.
        Every declared objective must be present with a finite numeric value;
        missing, boolean, NaN and infinite values raise ``ValueError``.
        """
        if not isinstance(metrics, Mapping):
            raise ValueError("objective metrics must be a mapping")
        if isinstance(objectives, (str, bytes)) or not isinstance(objectives, Sequence):
            raise ValueError("objectives must be a sequence of objective declarations")
        scores: list[ObjectiveScore] = []
        for objective in objectives:
            name, direction, bounds = _objective_declaration(objective)
            if name not in metrics:
                raise ValueError(f"objective metric {name!r} is missing")
            scores.append(
                ObjectiveScore(
                    name=name,
                    direction=direction,
                    value=metrics[name],  # type: ignore[arg-type]
                    bounds=bounds,
                )
            )
        return cls(tuple(scores))

    @classmethod
    def from_record(cls, record: object) -> ObjectiveScoreVector:
        """Strictly restore a vector written by :meth:`to_record`."""
        if not isinstance(record, Mapping):
            raise ValueError("objective score record must be a mapping")
        unsupported = sorted(set(record) - _OBJECTIVE_SCORE_RECORD_FIELDS)
        if unsupported:
            raise ValueError(f"objective score record has unsupported fields {unsupported}")
        if record.get("policy") != OBJECTIVE_SCORE_VECTOR_POLICY:
            raise ValueError("objective score record policy is unsupported")
        entries = record.get("objectives")
        if not isinstance(entries, list):
            raise ValueError("objective score record objectives must be a list")
        scores: list[ObjectiveScore] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise ValueError(f"objective score record objectives[{index}] must be a mapping")
            if set(entry) != _OBJECTIVE_SCORE_ENTRY_FIELDS:
                raise ValueError(
                    f"objective score record objectives[{index}] fields must be "
                    f"{sorted(_OBJECTIVE_SCORE_ENTRY_FIELDS)}"
                )
            score = ObjectiveScore(
                name=entry["name"],
                direction=entry["direction"],
                value=entry["value"],
                bounds=entry["bounds"],
            )
            normalized = entry["normalized"]
            if (
                isinstance(normalized, bool)
                or not isinstance(normalized, Real)
                or float(normalized) != score.normalized
            ):
                raise ValueError(
                    f"objective score record objectives[{index}].normalized does not "
                    "match its value, direction and bounds"
                )
            if entry["clamped"] is not score.clamped:
                raise ValueError(
                    f"objective score record objectives[{index}].clamped does not "
                    "match its value and bounds"
                )
            scores.append(score)
        vector = cls(tuple(scores))
        if record.get("metric_order") != list(vector.names):
            raise ValueError("objective score record metric_order must match objectives")
        return vector

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(score.name for score in self.scores)

    def raw_metrics(self) -> dict[str, float]:
        return {score.name: score.value for score in self.scores}

    def normalized_metrics(self) -> dict[str, float]:
        return {score.name: score.normalized for score in self.scores}

    def oriented_values(self) -> tuple[float, ...]:
        return tuple(score.oriented for score in self.scores)

    def clamped_names(self) -> tuple[str, ...]:
        return tuple(score.name for score in self.scores if score.clamped)

    def is_comparable(self, other: ObjectiveScoreVector) -> bool:
        return isinstance(other, ObjectiveScoreVector) and [
            (score.name, score.direction) for score in self.scores
        ] == [(score.name, score.direction) for score in other.scores]

    def dominates(self, other: ObjectiveScoreVector) -> bool:
        """Strict Pareto dominance over raw oriented values, all objectives kept."""
        if not self.is_comparable(other):
            raise ValueError(
                "objective score vectors must declare the same objectives and directions"
            )
        left = self.oriented_values()
        right = other.oriented_values()
        return all(a >= b for a, b in zip(left, right)) and any(
            a > b for a, b in zip(left, right)
        )

    def to_record(self) -> dict[str, object]:
        return {
            "policy": OBJECTIVE_SCORE_VECTOR_POLICY,
            "metric_order": list(self.names),
            "objectives": [score.to_record() for score in self.scores],
        }


def objective_scores_dominate(
    left: ObjectiveScoreVector,
    right: ObjectiveScoreVector,
) -> bool:
    """Lossless Pareto dominance; vectors must share objectives and polarity."""
    if not isinstance(left, ObjectiveScoreVector) or not isinstance(
        right, ObjectiveScoreVector
    ):
        raise ValueError("Pareto dominance requires ObjectiveScoreVector values")
    return left.dominates(right)


def program_objective_scores(program: Program) -> ObjectiveScoreVector | None:
    """The objective vector recorded at archive admission, strictly validated."""
    admission = program.metadata.get("archive_admission")
    if not isinstance(admission, Mapping):
        return None
    record = admission.get("objective_scores")
    if record is None:
        return None
    return ObjectiveScoreVector.from_record(record)


def _objective_declaration(objective: object) -> tuple[str, str, tuple[float, float]]:
    if isinstance(objective, Mapping):
        name = objective.get("name")
        direction = objective.get("direction", "maximize")
        bounds = objective.get("bounds", (0.0, 1.0))
    else:
        try:
            name = getattr(objective, "name")
            direction = getattr(objective, "direction")
            bounds = getattr(objective, "bounds")
        except AttributeError as exc:
            raise ValueError(
                "objective declarations need name, direction and bounds"
            ) from exc
    if not isinstance(name, str):
        raise ValueError("objective declaration name must be a string")
    if not isinstance(direction, str):
        raise ValueError(f"objective {name!r} direction must be 'maximize' or 'minimize'")
    if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
        raise ValueError(f"objective {name!r} bounds must be a (lo, hi) pair")
    return name, direction, (bounds[0], bounds[1])  # type: ignore[return-value]
