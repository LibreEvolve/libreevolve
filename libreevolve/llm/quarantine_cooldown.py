"""Capped, exponential, resumable quarantine cooldown for role-route backends.

The ensemble's existing policy (``role_failure_quarantine_after``) quarantines a
backend for a role after N consecutive exhausted failures. Without a cooldown
that quarantine only ends on a success the backend can no longer get. This
module adds the recovery half, for each quarantine key (a call role, or a #362
route role such as ``feedback`` that covers ``feedback:*`` labels):

* **entered** - the threshold quarantines a backend for
  ``min(base_calls * 2**level, max_calls)`` logical calls of that key.
* **released** - once that many calls have passed, the backend is eligible
  again, on probation.
* **reentered** - one exhausted failure on probation quarantines it again at
  ``level + 1``, so cooldowns double up to the cap.
* **recovered** - a success resets the level to 0 and ends probation.

The cooldown clock is the key's own logical-call counter, not wall time. Tests
are therefore deterministic without sleeps, and a saved snapshot resumes at
exactly the same point, which a wall clock could not do across a restart.
Cancellations never reach this module: the ensemble counts them as neither a
failure nor a success.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

QUARANTINE_COOLDOWN_POLICY = "role_route_capped_exponential_call_cooldown_v1"
QUARANTINE_COOLDOWN_STATE_SCHEMA = "libreevolve.provider_quarantine_cooldown_state.v1"
QUARANTINE_TRANSITION_SCHEMA = "libreevolve.provider_quarantine_transition.v1"
QUARANTINE_TRANSITION_EVENTS = ("entered", "released", "reentered", "recovered")
MAX_COOLDOWN_CALLS = 1_000_000
MAX_TRANSITION_LOG = 100
_MAX_LEVEL = 40  # 2**40 exceeds any allowed cap, so the level never needs to grow further
_STATE_FIELDS = frozenset({"schema", "policy", "cooldowns", "clocks", "backends", "transition_counts"})
_BACKEND_FIELDS = frozenset({"backend_idx", "level", "quarantined", "release_at_call", "probation"})


class QuarantineCooldownError(ValueError):
    """Invalid cooldown configuration or snapshot."""


@dataclass(frozen=True)
class CooldownSpec:
    base_calls: int
    max_calls: int

    def cooldown_for(self, level: int) -> int:
        return min(self.base_calls * (2 ** min(level, _MAX_LEVEL)), self.max_calls)

    def as_record(self) -> dict[str, int]:
        return {"base_calls": self.base_calls, "max_calls": self.max_calls}


def _positive_int(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_COOLDOWN_CALLS:
        raise QuarantineCooldownError(f"{path} must be an integer in [1, {MAX_COOLDOWN_CALLS}]")
    return value


def _non_negative_int(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise QuarantineCooldownError(f"{path} must be a non-negative integer")
    return value


def parse_quarantine_cooldowns(
    raw: object,
    *,
    thresholds: Mapping[str, int],
) -> dict[str, CooldownSpec]:
    """Validate ``{key: {"base_calls": int, "max_calls": int}}``.

    Every key must also have a ``role_failure_quarantine_after`` threshold,
    because a cooldown only shortens a quarantine that the threshold started.
    """
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise QuarantineCooldownError("llm role_quarantine_cooldown must be a mapping")
    specs: dict[str, CooldownSpec] = {}
    for key, spec in raw.items():
        path = f"llm role_quarantine_cooldown[{key!r}]"
        if not isinstance(key, str) or not key:
            raise QuarantineCooldownError("llm role_quarantine_cooldown keys must be role labels")
        if key not in thresholds:
            raise QuarantineCooldownError(
                f"{path} needs a matching role_failure_quarantine_after threshold"
            )
        if not isinstance(spec, Mapping) or set(spec) - {"base_calls", "max_calls"}:
            raise QuarantineCooldownError(f"{path} must map only base_calls and max_calls")
        base = _positive_int(spec.get("base_calls"), f"{path}.base_calls")
        cap = _positive_int(spec.get("max_calls", base), f"{path}.max_calls")
        if cap < base:
            raise QuarantineCooldownError(f"{path}.max_calls must be >= base_calls")
        specs[key] = CooldownSpec(base, cap)
    return dict(sorted(specs.items()))


@dataclass
class _BackendCooldown:
    level: int = 0
    quarantined: bool = False
    release_at_call: int | None = None
    probation: bool = False


class QuarantineCooldown:
    """Per-key cooldown clocks and per-backend quarantine levels."""

    def __init__(self, specs: Mapping[str, CooldownSpec]) -> None:
        self.specs = dict(sorted(specs.items()))
        self._clocks: dict[str, int] = {key: 0 for key in self.specs}
        self._backends: dict[str, dict[int, _BackendCooldown]] = {key: {} for key in self.specs}
        self._transition_counts = {event: 0 for event in QUARANTINE_TRANSITION_EVENTS}
        self._log: list[dict[str, Any]] = []

    def has(self, key: str) -> bool:
        return key in self.specs

    def clock(self, key: str) -> int:
        return self._clocks[key]

    def in_probation(self, key: str, backend_idx: int) -> bool:
        state = self._backends.get(key, {}).get(backend_idx)
        return state is not None and state.probation

    def tick(self, key: str) -> list[dict[str, Any]]:
        """Advance ``key``'s call clock and release backends whose cooldown ended."""
        self._clocks[key] += 1
        now = self._clocks[key]
        released = []
        for idx, state in sorted(self._backends[key].items()):
            if state.quarantined and state.release_at_call is not None and now >= state.release_at_call:
                state.quarantined = False
                state.release_at_call = None
                state.probation = True
                released.append(self._transition("released", key, idx, state, cooldown_calls=None))
        return released

    def quarantine(self, key: str, backend_idx: int) -> dict[str, Any]:
        """Quarantine a backend: ``entered`` first, ``reentered`` from probation."""
        state = self._backends[key].setdefault(backend_idx, _BackendCooldown())
        event = "entered"
        if state.probation:
            state.level = min(state.level + 1, _MAX_LEVEL)
            event = "reentered"
        cooldown = self.specs[key].cooldown_for(state.level)
        state.quarantined = True
        state.probation = False
        state.release_at_call = self._clocks[key] + cooldown
        return self._transition(event, key, backend_idx, state, cooldown_calls=cooldown)

    def succeed(self, key: str, backend_idx: int) -> dict[str, Any] | None:
        """Reset level and probation; returns ``recovered`` if there was anything to reset."""
        state = self._backends[key].get(backend_idx)
        if state is None or (state.level == 0 and not state.probation and not state.quarantined):
            return None
        state.level = 0
        state.probation = False
        state.quarantined = False
        state.release_at_call = None
        return self._transition("recovered", key, backend_idx, state, cooldown_calls=None)

    def _transition(
        self,
        event: str,
        key: str,
        backend_idx: int,
        state: _BackendCooldown,
        *,
        cooldown_calls: int | None,
    ) -> dict[str, Any]:
        record = {
            "schema": QUARANTINE_TRANSITION_SCHEMA,
            "policy": QUARANTINE_COOLDOWN_POLICY,
            "event": event,
            "quarantine_key": key,
            "backend_idx": backend_idx,
            "level": state.level,
            "cooldown_calls": cooldown_calls,
            "release_at_call": state.release_at_call,
            "role_call_clock": self._clocks[key],
        }
        self._transition_counts[event] += 1
        self._log.append(dict(record))
        del self._log[:-MAX_TRANSITION_LOG]
        return record

    # -- persistence and reporting -------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema": QUARANTINE_COOLDOWN_STATE_SCHEMA,
            "policy": QUARANTINE_COOLDOWN_POLICY,
            "cooldowns": {key: spec.as_record() for key, spec in self.specs.items()},
            "clocks": dict(self._clocks),
            "backends": {
                key: [
                    {
                        "backend_idx": idx,
                        "level": state.level,
                        "quarantined": state.quarantined,
                        "release_at_call": state.release_at_call,
                        "probation": state.probation,
                    }
                    for idx, state in sorted(states.items())
                ]
                for key, states in self._backends.items()
            },
            "transition_counts": dict(self._transition_counts),
        }

    def summary(self) -> dict[str, Any]:
        snapshot = self.snapshot()
        snapshot["recent_transitions"] = [dict(item) for item in self._log]
        snapshot["evidence_scope"] = "offline_ensemble_policy_not_live_provider_health"
        return snapshot

    def restore(self, raw: object, *, backend_count: int) -> None:
        clocks, backends, counts = validate_quarantine_cooldown_state(
            raw, backend_count=backend_count, specs=self.specs
        )
        self._clocks = clocks
        self._backends = backends
        self._transition_counts = counts
        self._log = []


def validate_quarantine_cooldown_state(
    raw: object,
    *,
    backend_count: int,
    specs: Mapping[str, CooldownSpec] | None = None,
) -> tuple[dict[str, int], dict[str, dict[int, _BackendCooldown]], dict[str, int]]:
    """Validate a ``provider_quarantine_cooldown_state`` snapshot."""
    if not isinstance(raw, Mapping) or set(raw) != _STATE_FIELDS:
        raise QuarantineCooldownError(
            f"provider_quarantine_cooldown_state must have exactly {sorted(_STATE_FIELDS)}"
        )
    if raw["schema"] != QUARANTINE_COOLDOWN_STATE_SCHEMA or raw["policy"] != QUARANTINE_COOLDOWN_POLICY:
        raise QuarantineCooldownError("provider_quarantine_cooldown_state schema or policy is unsupported")
    cooldowns = raw["cooldowns"]
    if not isinstance(cooldowns, Mapping):
        raise QuarantineCooldownError("provider_quarantine_cooldown_state cooldowns must be a mapping")
    saved_specs = parse_quarantine_cooldowns(cooldowns, thresholds={key: 1 for key in cooldowns})
    if specs is not None and saved_specs != dict(specs):
        raise QuarantineCooldownError(
            "provider_quarantine_cooldown_state was saved with a different cooldown configuration"
        )
    keys = set(saved_specs)
    clocks_raw, backends_raw, counts_raw = raw["clocks"], raw["backends"], raw["transition_counts"]
    if not isinstance(clocks_raw, Mapping) or set(clocks_raw) != keys:
        raise QuarantineCooldownError("provider_quarantine_cooldown_state clocks must cover every key")
    if not isinstance(backends_raw, Mapping) or set(backends_raw) != keys:
        raise QuarantineCooldownError("provider_quarantine_cooldown_state backends must cover every key")
    if not isinstance(counts_raw, Mapping) or set(counts_raw) != set(QUARANTINE_TRANSITION_EVENTS):
        raise QuarantineCooldownError("provider_quarantine_cooldown_state transition_counts are invalid")
    clocks = {key: _non_negative_int(clocks_raw[key], f"clocks[{key!r}]") for key in sorted(keys)}
    counts = {
        event: _non_negative_int(counts_raw[event], f"transition_counts[{event!r}]")
        for event in QUARANTINE_TRANSITION_EVENTS
    }
    backends: dict[str, dict[int, _BackendCooldown]] = {}
    for key in sorted(keys):
        items = backends_raw[key]
        if not isinstance(items, list):
            raise QuarantineCooldownError(f"backends[{key!r}] must be a list")
        states: dict[int, _BackendCooldown] = {}
        for item in items:
            if not isinstance(item, Mapping) or set(item) != _BACKEND_FIELDS:
                raise QuarantineCooldownError(f"backends[{key!r}] entries must have {sorted(_BACKEND_FIELDS)}")
            idx = _non_negative_int(item["backend_idx"], f"backends[{key!r}].backend_idx")
            if idx >= backend_count or idx in states:
                raise QuarantineCooldownError(f"backends[{key!r}] has an invalid or duplicate backend_idx")
            level = _non_negative_int(item["level"], f"backends[{key!r}].level")
            if level > _MAX_LEVEL:
                raise QuarantineCooldownError(f"backends[{key!r}].level is out of range")
            quarantined, probation = item["quarantined"], item["probation"]
            if not isinstance(quarantined, bool) or not isinstance(probation, bool) or (quarantined and probation):
                raise QuarantineCooldownError(f"backends[{key!r}] quarantined/probation are inconsistent")
            release = item["release_at_call"]
            if quarantined != (release is not None):
                raise QuarantineCooldownError(f"backends[{key!r}] release_at_call must be set exactly when quarantined")
            if release is not None:
                release = _non_negative_int(release, f"backends[{key!r}].release_at_call")
            states[idx] = _BackendCooldown(level, quarantined, release, probation)
        backends[key] = states
    return clocks, backends, counts
