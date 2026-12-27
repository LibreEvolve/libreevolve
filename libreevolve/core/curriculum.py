"""Validate and prepare independent configurations for a search curriculum.

Preparation is purely in memory: it neither creates run directories nor runs
phases. Directory names are single portable relative path components; callers
that later open them must enforce their own filesystem and link boundaries.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, fields
from typing import Literal
import unicodedata

from libreevolve.core.candidate import candidate_path_collision_key
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.path_utils import is_windows_reserved_name


HandoffMode = Literal["best_program", "top_k_archive", "best_construction"]
_HANDOFF_MODES = frozenset({"best_program", "top_k_archive", "best_construction"})


@dataclass
class CurriculumPhaseSpec:
    """A phase's name, Config overrides, and eventual handoff mode."""

    name: str
    config_overrides: Mapping[str, object] = field(default_factory=dict)
    handoff_mode: HandoffMode = "best_program"


@dataclass(frozen=True)
class PreparedCurriculumPhase:
    """Validated phase metadata and its independently owned configuration."""

    name: str
    directory: str
    handoff_mode: HandoffMode
    config: Config


def _directory_key(name: object) -> str:
    if not isinstance(name, str) or not name or name in {".", ".."}:
        raise ValueError("phase name must be a nonempty directory component")
    if name != name.strip() or name.endswith(".") or any(
        char in '<>:"/\\|?*' or unicodedata.category(char).startswith("C")
        for char in name
    ):
        raise ValueError(f"unsafe phase directory name: {name!r}")
    try:
        too_long = len(name.encode("utf-8")) > 255
    except UnicodeEncodeError as exc:
        raise ValueError("phase name must be valid Unicode") from exc
    normalized = unicodedata.normalize("NFKC", name)
    if too_long or is_windows_reserved_name(normalized):
        raise ValueError(f"unsafe phase directory name: {name!r}")
    return candidate_path_collision_key(normalized)


def prepare_curriculum(
    base_config: Config, phases: Sequence[CurriculumPhaseSpec]
) -> list[PreparedCurriculumPhase]:
    """Validate all phases and return independent configurations in order.

    Each override is applied to the original base, never to the preceding
    phase. No filesystem access or execution is performed.
    """
    if not isinstance(base_config, Config):
        raise TypeError("base_config must be a Config")
    if not isinstance(phases, Sequence) or isinstance(phases, (str, bytes)) or not phases:
        raise ValueError("curriculum must contain an ordered nonempty phase list")
    config_fields = {item.name for item in fields(Config) if item.init}
    prepared = []
    used_names = set()
    for phase in phases:
        if not isinstance(phase, CurriculumPhaseSpec):
            raise ValueError("each phase must be a CurriculumPhaseSpec")
        key = _directory_key(phase.name)
        if key in used_names:
            raise ValueError(f"duplicate or colliding phase name: {phase.name!r}")
        used_names.add(key)
        if not isinstance(phase.handoff_mode, str) or phase.handoff_mode not in _HANDOFF_MODES:
            raise ValueError(f"invalid handoff mode: {phase.handoff_mode!r}")
        if not isinstance(phase.config_overrides, Mapping):
            raise ValueError("config_overrides must be a mapping")
        unknown = set(phase.config_overrides) - config_fields
        if unknown:
            raise ConfigError(f"unknown config options: {sorted(map(str, unknown))}")
        values = {name: deepcopy(getattr(base_config, name)) for name in config_fields}
        values.update(deepcopy(dict(phase.config_overrides)))
        config = Config(**values)
        prepared.append(PreparedCurriculumPhase(phase.name, phase.name, phase.handoff_mode, config))
    return prepared
