"""Independent per-role LLM routing for planner, mutation, critique, feedback and meta-prompt.

Each routable role family can own a route: the backend indices it may reach,
optional seeded sampling weights, its own fallback switch and its own logical
call limit.  A role with no route keeps using the single shared ensemble
behaviour unchanged, and an ensemble configured with no routes at all emits
exactly the records it emitted before this module existed.

Role labels map to route families by their prefix before the first ``:``, so
``feedback:correctness`` uses the ``feedback`` route.

Weighted selection is deterministic: draw ``n`` for role ``r`` under seed ``s``
is ``sha256("libreevolve.llm_role_route_draw.v1|s|r|n")`` mapped to ``[0, 1)``
and resolved, in exact rational arithmetic, against the cumulative weights of
the still-eligible backends in route order.  The per-role draw counters and per-role, per-backend selection
counts are saved in the ensemble's scheduler snapshot and restored on resume.

This is offline routing evidence: scripted fake backends can prove each role
reaches only its configured backends.  It says nothing about whether distinct
live model endpoints behave differently.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math

ROUTABLE_ROLES: tuple[str, ...] = ("critique", "feedback", "meta_prompt", "mutation", "planner")
ROLE_ROUTE_RECORD_SCHEMA = "libreevolve.llm_role_route.v1"
ROLE_ROUTING_STATE_SCHEMA = "libreevolve.llm_role_routing_state.v1"
ROLE_ROUTING_DRAW_POLICY = "sha256_role_counter_weighted_draw_v1"
SELECTION_WEIGHTED = "weighted"
SELECTION_BANDIT = "bandit"
_DRAW_DOMAIN = "libreevolve.llm_role_route_draw.v1"
_ROUTE_FIELDS = frozenset({"backends", "weights", "fallback", "max_calls"})
_STATE_FIELDS = frozenset(
    {"schema", "draw_policy", "seed", "routes_sha256", "draws_by_role", "selections_by_role"}
)
_MAX_SEED = 2**63 - 1


class RoleRoutingError(ValueError):
    """Base class for invalid per-role routing configuration or state."""


class UnknownLLMRoleError(RoleRoutingError):
    """A route names a role family that is not routable."""


class InvalidRoleRouteWeightError(RoleRoutingError):
    """A route's sampling weights are missing, mis-sized, non-finite or not positive."""


class InvalidRoleRouteError(RoleRoutingError):
    """A route's backends, fallback, limit or field set is invalid."""


class RoleRoutingStateError(RoleRoutingError):
    """A saved routing snapshot cannot restore into this ensemble."""


@dataclass(frozen=True)
class RoleRoute:
    role: str
    backend_indices: tuple[int, ...]
    weights: tuple[float, ...] | None = None
    fallback: bool | None = None
    max_calls: int | None = None

    @property
    def selection(self) -> str:
        return SELECTION_BANDIT if self.weights is None else SELECTION_WEIGHTED

    def as_record(self) -> dict:
        return {
            "backends": list(self.backend_indices),
            "weights": None if self.weights is None else list(self.weights),
            "fallback": self.fallback,
            "max_calls": self.max_calls,
        }


def route_family(role: str) -> str:
    """Return the route family of a call role label (its prefix before ``:``)."""
    return role.split(":", 1)[0]


def parse_role_routes(raw: object, *, backend_count: int) -> dict[str, RoleRoute]:
    """Validate a ``{role: {backends, weights?, fallback?, max_calls?}}`` mapping."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise InvalidRoleRouteError("llm role_routes must be a mapping of role to route")
    routes: dict[str, RoleRoute] = {}
    for role, spec in raw.items():
        if not isinstance(role, str) or role not in ROUTABLE_ROLES:
            raise UnknownLLMRoleError(
                f"llm role_routes has unknown role {role!r}; "
                f"expected one of {list(ROUTABLE_ROLES)}"
            )
        routes[role] = _parse_route(role, spec, backend_count=backend_count)
    return dict(sorted(routes.items()))


def _parse_route(role: str, spec: object, *, backend_count: int) -> RoleRoute:
    path = f"llm role_routes[{role!r}]"
    if not isinstance(spec, Mapping):
        raise InvalidRoleRouteError(f"{path} must be a mapping")
    unknown = sorted(str(key) for key in spec if key not in _ROUTE_FIELDS)
    if unknown:
        raise InvalidRoleRouteError(f"{path} has unsupported fields: {unknown}")
    raw_backends = spec.get("backends")
    if not isinstance(raw_backends, (list, tuple)) or not raw_backends:
        raise InvalidRoleRouteError(f"{path}.backends must be a non-empty list of backend indices")
    indices: list[int] = []
    for position, value in enumerate(raw_backends):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
            or value >= backend_count
        ):
            raise InvalidRoleRouteError(
                f"{path}.backends[{position}] must be a backend index between 0 and "
                f"{backend_count - 1}"
            )
        if value in indices:
            raise InvalidRoleRouteError(f"{path}.backends lists backend {value} twice")
        indices.append(value)
    weights = _parse_weights(path, spec.get("weights"), len(indices))
    fallback = spec.get("fallback")
    if fallback is not None and not isinstance(fallback, bool):
        raise InvalidRoleRouteError(f"{path}.fallback must be a boolean or omitted")
    max_calls = spec.get("max_calls")
    if max_calls is not None and (
        isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 0
    ):
        raise InvalidRoleRouteError(f"{path}.max_calls must be a non-negative integer or omitted")
    return RoleRoute(
        role=role,
        backend_indices=tuple(indices),
        weights=weights,
        fallback=fallback,
        max_calls=max_calls,
    )


def _parse_weights(path: str, raw: object, backend_count: int) -> tuple[float, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise InvalidRoleRouteWeightError(f"{path}.weights must be a list of numbers")
    if len(raw) != backend_count:
        raise InvalidRoleRouteWeightError(
            f"{path}.weights has {len(raw)} entries but backends has {backend_count}"
        )
    weights: list[float] = []
    for position, value in enumerate(raw):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidRoleRouteWeightError(f"{path}.weights[{position}] must be a number")
        numeric = float(value)
        if not math.isfinite(numeric) or numeric <= 0.0:
            raise InvalidRoleRouteWeightError(
                f"{path}.weights[{position}] must be finite and greater than zero"
            )
        weights.append(numeric)
    return tuple(weights)


def routes_sha256(routes: Mapping[str, RoleRoute]) -> str:
    canonical = json.dumps(
        {role: route.as_record() for role, route in sorted(routes.items())},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def weighted_draw_index(
    seed: int,
    role: str,
    draw: int,
    weights: list[float] | tuple[float, ...],
) -> int:
    """Map draw ``draw`` for ``role`` onto an index of ``weights``."""
    if not weights:
        raise RoleRoutingError("weighted draw needs at least one weight")
    digest = hashlib.sha256(f"{_DRAW_DOMAIN}|{seed}|{role}|{draw}".encode("utf-8")).digest()
    # Exact rational arithmetic: every float weight is a finite binary
    # fraction, so the chosen index never depends on platform rounding.
    exact = [Fraction(weight) for weight in weights]
    target = Fraction(int.from_bytes(digest[:8], "big"), 2**64) * sum(exact)
    cumulative = Fraction(0)
    for index, weight in enumerate(exact):
        cumulative += weight
        if target < cumulative:
            return index
    return len(weights) - 1


class RoleRouter:
    """Owns configured routes plus their seeded draw and selection counters."""

    def __init__(
        self,
        routes: Mapping[str, RoleRoute],
        *,
        backend_count: int,
        seed: int,
    ) -> None:
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= _MAX_SEED:
            raise RoleRoutingError(f"role routing seed must be an integer in [0, {_MAX_SEED}]")
        self.routes = dict(sorted(routes.items()))
        self.backend_count = backend_count
        self.seed = seed
        self._routes_sha256 = routes_sha256(self.routes)
        self._draws: dict[str, int] = {role: 0 for role in self.routes}
        self._selections: dict[str, list[int]] = {
            role: [0] * backend_count for role in self.routes
        }

    def route_for(self, role: str) -> RoleRoute | None:
        return self.routes.get(route_family(role))

    def select_weighted(self, route: RoleRoute, excluded: set[int]) -> tuple[int, int]:
        """Return ``(backend_index, draw_number)`` among non-excluded route backends."""
        if route.weights is None:
            raise RoleRoutingError(f"route {route.role!r} has no weights")
        eligible = [
            (index, weight)
            for index, weight in zip(route.backend_indices, route.weights)
            if index not in excluded
        ]
        if not eligible:
            raise RoleRoutingError(f"no eligible backend remains for role route {route.role!r}")
        draw = self._draws[route.role]
        self._draws[route.role] = draw + 1
        position = weighted_draw_index(
            self.seed,
            route.role,
            draw,
            [weight for _, weight in eligible],
        )
        return eligible[position][0], draw

    def note_selection(self, route: RoleRoute, backend_idx: int) -> None:
        self._selections[route.role][backend_idx] += 1

    def call_record(self, route: RoleRoute, *, draw: int | None) -> dict:
        return {
            "schema": ROLE_ROUTE_RECORD_SCHEMA,
            "route_role": route.role,
            "selection": route.selection,
            "allowed_backend_indices": list(route.backend_indices),
            "weights": None if route.weights is None else list(route.weights),
            "draw": draw,
            "draw_policy": ROLE_ROUTING_DRAW_POLICY if route.weights is not None else None,
        }

    def snapshot(self) -> dict:
        return {
            "schema": ROLE_ROUTING_STATE_SCHEMA,
            "draw_policy": ROLE_ROUTING_DRAW_POLICY,
            "seed": self.seed,
            "routes_sha256": self._routes_sha256,
            "draws_by_role": dict(self._draws),
            "selections_by_role": {
                role: list(counts) for role, counts in self._selections.items()
            },
        }

    def summary(self) -> dict:
        return {
            "schema": ROLE_ROUTING_STATE_SCHEMA,
            "routes": {role: route.as_record() for role, route in self.routes.items()},
            "draws_by_role": dict(self._draws),
            "selections_by_role": {
                role: list(counts) for role, counts in self._selections.items()
            },
            "evidence_scope": "offline_routing_only_not_live_model_verification",
        }

    def restore(self, raw: object) -> None:
        draws, selections = self.validate_state(raw)
        self._draws = draws
        self._selections = selections

    def validate_state(self, raw: object) -> tuple[dict[str, int], dict[str, list[int]]]:
        """Validate a snapshot against this router without changing its counters."""
        draws, selections = validate_role_routing_state(
            raw,
            backend_count=self.backend_count,
            expected_routes_sha256=self._routes_sha256,
            expected_seed=self.seed,
            roles=tuple(self.routes),
        )
        for role, route in self.routes.items():
            if route.weights is None and draws[role]:
                raise RoleRoutingStateError(
                    f"role_routing_state draws_by_role[{role!r}] must be zero for an unweighted route"
                )
            if any(
                count and index not in route.backend_indices
                for index, count in enumerate(selections[role])
            ):
                raise RoleRoutingStateError(
                    f"role_routing_state selections_by_role[{role!r}] includes a backend outside its route"
                )
        return draws, selections


def validate_role_routing_state(
    raw: object,
    *,
    backend_count: int,
    expected_routes_sha256: str | None = None,
    expected_seed: int | None = None,
    roles: tuple[str, ...] | None = None,
) -> tuple[dict[str, int], dict[str, list[int]]]:
    """Validate a ``role_routing_state`` snapshot and return its counters."""
    if not isinstance(raw, Mapping):
        raise RoleRoutingStateError("role_routing_state must be a mapping")
    unknown = sorted(str(key) for key in raw if key not in _STATE_FIELDS)
    missing = sorted(_STATE_FIELDS - set(raw))
    if unknown or missing:
        raise RoleRoutingStateError(
            f"role_routing_state fields invalid: unknown={unknown} missing={missing}"
        )
    if raw["schema"] != ROLE_ROUTING_STATE_SCHEMA:
        raise RoleRoutingStateError(f"role_routing_state schema must be {ROLE_ROUTING_STATE_SCHEMA}")
    if raw["draw_policy"] != ROLE_ROUTING_DRAW_POLICY:
        raise RoleRoutingStateError("role_routing_state draw_policy is not supported")
    seed = raw["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= _MAX_SEED:
        raise RoleRoutingStateError("role_routing_state seed must be a non-negative integer")
    if expected_seed is not None and seed != expected_seed:
        raise RoleRoutingStateError("role_routing_state seed does not match this ensemble")
    digest = raw["routes_sha256"]
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise RoleRoutingStateError("role_routing_state routes_sha256 must be a sha256 hex digest")
    if expected_routes_sha256 is not None and digest != expected_routes_sha256:
        raise RoleRoutingStateError(
            "role_routing_state was saved with different role routes than this ensemble"
        )
    draws_raw = raw["draws_by_role"]
    selections_raw = raw["selections_by_role"]
    if not isinstance(draws_raw, Mapping) or not isinstance(selections_raw, Mapping):
        raise RoleRoutingStateError("role_routing_state counters must be mappings")
    expected_roles = set(draws_raw) if roles is None else set(roles)
    if set(draws_raw) != expected_roles or set(selections_raw) != expected_roles:
        raise RoleRoutingStateError("role_routing_state roles do not match the configured routes")
    draws: dict[str, int] = {}
    selections: dict[str, list[int]] = {}
    for role in sorted(expected_roles):
        if role not in ROUTABLE_ROLES:
            raise RoleRoutingStateError(f"role_routing_state has unknown role {role!r}")
        count = draws_raw[role]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise RoleRoutingStateError(f"role_routing_state draws_by_role[{role!r}] is invalid")
        vector = selections_raw[role]
        if (
            not isinstance(vector, list)
            or len(vector) != backend_count
            or any(
                isinstance(item, bool) or not isinstance(item, int) or item < 0
                for item in vector
            )
        ):
            raise RoleRoutingStateError(
                f"role_routing_state selections_by_role[{role!r}] must list "
                f"{backend_count} non-negative counts"
            )
        draws[role] = count
        selections[role] = list(vector)
    return draws, selections
