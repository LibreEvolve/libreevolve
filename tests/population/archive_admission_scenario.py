"""Deterministic admission and sampling scenario shared by the golden tests.

``tests/population/data/archive_admission_golden.json`` was captured from
``origin/main`` before validity, archive retention and sampling eligibility
were separated (#325). The default policy must keep reproducing it exactly.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from pathlib import Path

from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program

GOLDEN_PATH = Path(__file__).with_name("data") / "archive_admission_golden.json"

# Named default-policy variants pinned in the golden file. The single-island
# variant forces cell collisions, so it covers ``not_improving_cell`` and
# secondary-archive-only retention.
SCENARIO_VARIANTS: dict[str, dict] = {
    "default": {},
    "single_island": {"n_islands": 1, "map_elites_bins": 2, "elite_archive_size": 3},
}

PARENT_STRATEGIES = (
    "exploit",
    "explore",
    "metric",
    "frontier",
    "lineage",
    "novelty",
    "recency",
    "visit_balanced",
)
INSPIRATION_STRATEGIES = (
    "random",
    "selection",
    "metric",
    "frontier",
    "lineage",
    "novelty",
    "recency",
    "mixed",
    "metric_diverse",
)


def objective_schema() -> dict:
    return {
        "metrics": [
            {
                "name": "score",
                "direction": "maximize",
                "primary": True,
                "bounds": [0.0, 1.0],
            }
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def _program(
    index: int,
    code: str,
    fitness: float,
    *,
    is_valid: bool = True,
    parent_id: str | None = None,
) -> Program:
    finite = math.isfinite(fitness)
    program = Program(
        id=f"p{index:02d}",
        code=code,
        fitness=fitness if finite else 0.0,
        parent_id=parent_id,
        lineage=[parent_id] if parent_id else [],
        metrics={"score": fitness} if finite else {},
        evaluation={"is_valid": is_valid},
    )
    if not finite:
        # Program() refuses non-finite fitness; evaluators can still report it.
        program.fitness = fitness
    return program


def scenario_programs() -> list[Program]:
    """Fictional candidates covering every admission outcome family."""
    long_tail = "\n".join(f"v{i} = {i}" for i in range(40))
    return [
        _program(0, "x = 1", 0.40),
        _program(1, "def f():\n    return 2\n", 0.55, parent_id="p00"),
        _program(2, "x = 1", 0.10, parent_id="p00"),  # not improving its cell
        _program(3, "y = [i for i in range(9)]", 0.70, parent_id="p01"),
        _program(4, "z = 3", 0.90, is_valid=False, parent_id="p03"),  # invalid
        _program(5, "w = 4", float("nan"), parent_id="p03"),  # non-finite
        _program(6, "q = 5", -0.25, parent_id="p03"),  # below threshold
        _program(7, long_tail, 0.65, parent_id="p03"),
        _program(8, "x = 1", 0.45, parent_id="p02"),  # replaces its cell
        _program(9, "def f():\n    return 2\n", 0.20, parent_id="p01"),
        _program(10, long_tail + "\nextra = 1", 0.80, parent_id="p07"),
        _program(11, "y = [i for i in range(9)]", 0.69, parent_id="p03"),
    ]


def build_database(log_dir: Path, **config_overrides) -> ProgramDatabase:
    config = Config(
        log_dir=str(log_dir),
        problem_name="archive_admission_golden",
        **config_overrides,
    )
    return ProgramDatabase(
        config,
        objective_schema=objective_schema(),
        rng=random.Random(20261224),
    )


def run_scenario(log_dir: Path, **config_overrides) -> tuple[ProgramDatabase, dict]:
    db = build_database(log_dir, **config_overrides)
    admissions = []
    for program in scenario_programs():
        event = db.admit(program, threshold=0.0)
        if math.isfinite(program.fitness):
            # history.jsonl refuses non-finite fitness; the loop records those
            # candidates through failure history instead.
            db.log(program)
        admissions.append(event)
    parents = []
    for strategy in PARENT_STRATEGIES:
        selected = db.sample(strategy)
        parents.append(
            {
                "strategy": strategy,
                "selected": selected.id if selected is not None else None,
                "decision": db.last_sampling_decision(),
            }
        )
    for _ in range(4):
        selected = db.sample_mixed(0.5)
        parents.append(
            {
                "strategy": "mixed",
                "selected": selected.id if selected is not None else None,
                "decision": db.last_sampling_decision(),
            }
        )
    inspirations = []
    for strategy in INSPIRATION_STRATEGIES:
        selected = db.sample_diverse(3, exclude_ids={"p03"}, strategy=strategy)
        inspirations.append(
            {
                "strategy": strategy,
                "selected": [program.id for program in selected],
                "decision": db.last_sampling_decision(),
            }
        )
    result = {
        "admissions": admissions,
        "parents": parents,
        "inspirations": inspirations,
        "archive_state": db.archive_state_snapshot(),
        "best": db.best().id,
        "all_program_ids": [program.id for program in db.all_programs()],
    }
    return db, canonical_floats(json.loads(json.dumps(result, sort_keys=True)))


# Descriptor values such as ``diversity`` come from libm-backed arithmetic and
# differ by one ULP across platforms (macOS arm64 vs Linux x86-64), so floats
# are rounded before comparing and hashing. Ids, order and every selection
# decision still compare exactly.
FLOAT_DECIMALS = 10


def canonical_floats(value: object) -> object:
    """Round every float to ``FLOAT_DECIMALS`` places, recursively."""
    if isinstance(value, dict):
        return {key: canonical_floats(item) for key, item in value.items()}
    if isinstance(value, list):
        return [canonical_floats(item) for item in value]
    if isinstance(value, float) and math.isfinite(value):
        rounded = round(value, FLOAT_DECIMALS)
        return 0.0 if rounded == 0 else rounded
    return value


_SHA256_HEX = re.compile(r"\A[0-9a-f]{64}\Z")
DIGEST_PLACEHOLDER = "<sha256>"


def canonical_sha256(value: object) -> str:
    """SHA-256 over canonical JSON, digests included."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact_digests(value: object) -> object:
    """Replace 64-hex digests (RNG state hashes) with a placeholder.

    The golden file stores the redacted form so it stays readable and free
    of high-entropy strings; :func:`canonical_sha256` over the unredacted
    result pins the digests themselves.
    """
    if isinstance(value, dict):
        return {key: redact_digests(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_digests(item) for item in value]
    if isinstance(value, str) and _SHA256_HEX.match(value):
        return DIGEST_PLACEHOLDER
    return value


def load_golden() -> dict:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
