"""Route-specific invariants for restored routing checkpoints."""

from copy import deepcopy

import pytest

from libreevolve.llm.role_routing import (
    RoleRouter,
    RoleRoutingStateError,
    parse_role_routes,
    validate_role_routing_state,
)


def make_router():
    routes = parse_role_routes(
        {
            "critique": {"backends": [0]},
            "mutation": {"backends": [1, 2]},
            "planner": {"backends": [0, 2], "weights": [3, 1], "fallback": True},
        },
        backend_count=4,
    )
    return RoleRouter(routes, backend_count=4, seed=17)


def populated_router():
    router = make_router()
    planner = router.routes["planner"]
    index, _ = router.select_weighted(planner, set())
    router.note_selection(planner, index)
    # A fallback attempt is a valid selection even without an additional draw.
    router.note_selection(planner, 2)
    router.note_selection(router.routes["mutation"], 1)
    router.note_selection(router.routes["critique"], 0)
    return router


@pytest.mark.parametrize(
    ("role", "index"), [("planner", 1), ("mutation", 0)]
)
def test_restore_rejects_selections_outside_each_route_atomically(role, index):
    router = populated_router()
    before = router.snapshot()
    reference = make_router()
    reference.restore(before)
    tampered = deepcopy(before)
    # The other roles have valid, populated state.
    tampered["draws_by_role"]["planner"] += 8
    tampered["selections_by_role"][role][index] = 1

    with pytest.raises(RoleRoutingStateError):
        router.restore(tampered)
    assert router.snapshot() == before
    assert router.select_weighted(router.routes["planner"], set()) == reference.select_weighted(
        reference.routes["planner"], set()
    )


def test_restore_rejects_draws_for_unweighted_route_atomically():
    router = populated_router()
    before = router.snapshot()
    reference = make_router()
    reference.restore(before)
    tampered = deepcopy(before)
    tampered["draws_by_role"]["mutation"] = 1
    tampered["draws_by_role"]["planner"] += 8
    with pytest.raises(RoleRoutingStateError):
        router.restore(tampered)
    assert router.snapshot() == before
    assert router.select_weighted(router.routes["planner"], set()) == reference.select_weighted(
        reference.routes["planner"], set()
    )


@pytest.mark.parametrize("digest", ["g" * 64, "A" * 64, "0" * 63 + "\n"])
def test_standalone_validation_requires_canonical_digest(digest):
    snapshot = populated_router().snapshot()
    snapshot["routes_sha256"] = digest
    with pytest.raises(RoleRoutingStateError, match="routes_sha256"):
        validate_role_routing_state(snapshot, backend_count=4)


def test_restore_accepts_valid_fallback_selections_and_draws():
    source = populated_router()
    snapshot = source.snapshot()
    target = make_router()
    target.restore(snapshot)
    assert target.snapshot() == snapshot
    assert target.select_weighted(target.routes["planner"], set()) == source.select_weighted(
        source.routes["planner"], set()
    )
