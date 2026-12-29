"""Explicit offline parent selection using the TTT-Discover state selector.

This adapter only chooses among caller-supplied retained Programs and records
caller-supplied public rewards. It is not connected to the runtime loop,
archive, registry, or any provider.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Literal

from libreevolve.population.program import Program
from libreevolve.plugins.ttt_discover import StateStats, select_state


class ParentSelector:
    """Track parent rewards and select only from the retained eligible pool.

    ``programs`` defines the known retained parents. Each call to ``select``
    can narrow that pool with an eligible sequence. Stats survive temporary
    exclusion; callers construct a new selector when the retained population
    itself changes. Selection does not record a visit.
    """

    def __init__(
        self,
        programs: Sequence[Program],
        priors: Mapping[str, float],
        *,
        c_puct: float = 1.0,
        value: Literal["max", "mean"] = "max",
    ) -> None:
        if not isinstance(programs, Sequence) or isinstance(programs, (str, bytes)):
            raise ValueError("programs must be a sequence of Program objects")
        if not isinstance(priors, Mapping):
            raise ValueError("priors must map program IDs to finite numbers")
        retained: dict[str, Program] = {}
        for program in programs:
            if not isinstance(program, Program):
                raise ValueError("programs must contain Program objects")
            if not isinstance(program.id, str) or not program.id:
                raise ValueError("program IDs must be non-empty strings")
            if program.id in retained:
                raise ValueError("program IDs must be unique")
            retained[program.id] = program
        if set(priors) != set(retained):
            raise ValueError("priors must contain exactly one prior per program ID")
        self._programs = retained
        self._stats = {program_id: StateStats(priors[program_id]) for program_id in retained}
        # Validate policy at construction, including when the retained pool is empty.
        select_state({"_policy": StateStats(0)}, c_puct=c_puct, value=value)
        self._c_puct = c_puct
        self._value = value

    @property
    def stats(self) -> Mapping[str, StateStats]:
        """Return an immutable snapshot of accumulated public reward stats."""
        return MappingProxyType(dict(self._stats))

    def select(self, eligible: Sequence[Program] | None = None) -> Program | None:
        """Select a retained eligible Program; return ``None`` for an empty pool."""
        candidates = tuple(self._programs.values()) if eligible is None else eligible
        if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
            raise ValueError("eligible must be a sequence of Program objects")
        candidate_by_id: dict[str, Program] = {}
        for program in candidates:
            if not isinstance(program, Program):
                raise ValueError("eligible must contain Program objects")
            retained = self._programs.get(program.id)
            if retained is not program:
                raise ValueError("eligible programs must be retained Program objects")
            if program.id in candidate_by_id:
                raise ValueError("eligible program IDs must be unique")
            candidate_by_id[program.id] = program
        if not candidate_by_id:
            return None
        state_id = select_state(
            {program_id: self._stats[program_id] for program_id in candidate_by_id},
            c_puct=self._c_puct,
            value=self._value,
        )
        return candidate_by_id[state_id]

    def record_reward(self, parent_id: str, reward: int | float) -> None:
        """Record one finite public offspring reward for a known retained parent."""
        if not isinstance(parent_id, str) or parent_id not in self._stats:
            raise ValueError("parent_id must identify a known retained program")
        updated = self._stats[parent_id].record(reward)
        self._stats[parent_id] = updated
