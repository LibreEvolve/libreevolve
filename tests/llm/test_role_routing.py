"""Offline tests for independent per-role LLM routing (#362).

Scripted fake backends record every prompt they receive, so these tests prove
which backends each role reaches.  This is offline routing evidence only: it
does not verify that distinct live model endpoints behave differently.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.llm.ensemble import LLMEnsemble, LLMRoleCallLimitError, build_llm
from libreevolve.llm.role_routing import (
    ROLE_ROUTE_RECORD_SCHEMA,
    ROLE_ROUTING_STATE_SCHEMA,
    ROUTABLE_ROLES,
    InvalidRoleRouteError,
    InvalidRoleRouteWeightError,
    RoleRoutingError,
    RoleRoutingStateError,
    UnknownLLMRoleError,
    parse_role_routes,
    route_family,
    weighted_draw_index,
)


class ScriptedBackend:
    """Deterministic offline backend that logs the roles it served."""

    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.model = name
        self.name = name
        self.fail = fail
        self.roles: list[str] = []

    def generate(self, prompt: str, role: str | None = None) -> str:
        self.roles.append(str(role))
        if self.fail:
            raise RuntimeError(f"{self.name} scripted failure")
        return f"{self.name}:{role}:{len(prompt)}"


def _backends(count: int = 6, *, failing: tuple[int, ...] = ()) -> list[ScriptedBackend]:
    return [ScriptedBackend(f"fake-{i}", fail=i in failing) for i in range(count)]


ROUTES = {
    "mutation": {"backends": [0, 1]},
    "critique": {"backends": [2], "fallback": False},
    "feedback": {"backends": [3, 4], "weights": [3.0, 1.0]},
    "meta_prompt": {"backends": [5], "max_calls": 2},
}


def _drive(ensemble: LLMEnsemble, rounds: int = 6) -> None:
    for step in range(rounds):
        _, idx = ensemble.generate(f"mutate {step}", role="mutation")
        ensemble.record_reward(idx, 1.0 if idx == 0 else 0.25, ensemble.last_call["id"])
        ensemble.generate(f"critique {step}", role="critique")
        ensemble.generate(f"grade {step}", role="feedback:correctness")
        ensemble.generate(f"style {step}", role="feedback:style")


# --- validation --------------------------------------------------------------


def test_routable_roles_cover_the_five_route_families():
    assert set(ROUTABLE_ROLES) == {"mutation", "critique", "feedback", "meta_prompt", "planner"}
    assert route_family("feedback:correctness") == "feedback"
    assert route_family("meta_prompt") == "meta_prompt"


def test_unknown_role_is_rejected_with_typed_error():
    with pytest.raises(UnknownLLMRoleError, match="unknown role 'analysis'"):
        parse_role_routes({"analysis": {"backends": [0]}}, backend_count=2)
    with pytest.raises(UnknownLLMRoleError):
        LLMEnsemble(_backends(2), role_routes={"feedback:style": {"backends": [0]}})


@pytest.mark.parametrize(
    "weights, message",
    [
        ([1.0], "has 1 entries but backends has 2"),
        ([1.0, 0.0], "greater than zero"),
        ([1.0, -2.0], "greater than zero"),
        ([1.0, float("nan")], "finite"),
        ([1.0, float("inf")], "finite"),
        ([1.0, True], "must be a number"),
        ([1.0, "2"], "must be a number"),
        ("1,2", "must be a list"),
    ],
)
def test_invalid_weights_are_rejected_with_typed_error(weights, message):
    with pytest.raises(InvalidRoleRouteWeightError, match=message):
        parse_role_routes(
            {"feedback": {"backends": [0, 1], "weights": weights}},
            backend_count=2,
        )


@pytest.mark.parametrize(
    "route, message",
    [
        ({"backends": []}, "non-empty list"),
        ({"backends": [2]}, "between 0 and 1"),
        ({"backends": [True]}, "between 0 and 1"),
        ({"backends": [0, 0]}, "twice"),
        ({"backends": [0], "fallback": "yes"}, "fallback must be a boolean"),
        ({"backends": [0], "max_calls": -1}, "max_calls"),
        ({"backends": [0], "temperature": 0.1}, "unsupported fields"),
        ([0], "must be a mapping"),
    ],
)
def test_invalid_route_shapes_are_rejected(route, message):
    with pytest.raises(InvalidRoleRouteError, match=message):
        parse_role_routes({"critique": route}, backend_count=2)


def test_routing_errors_share_a_value_error_base():
    for error in (
        UnknownLLMRoleError,
        InvalidRoleRouteWeightError,
        InvalidRoleRouteError,
        RoleRoutingStateError,
    ):
        assert issubclass(error, RoleRoutingError)
        assert issubclass(error, ValueError)


def test_route_and_role_backend_indices_cannot_both_configure_a_role():
    with pytest.raises(InvalidRoleRouteError, match="feedback:style"):
        LLMEnsemble(
            _backends(3),
            role_backend_indices={"feedback:style": [1]},
            role_routes={"feedback": {"backends": [2]}},
        )


# --- independent routing -----------------------------------------------------


def test_each_role_reaches_only_its_configured_backends():
    backends = _backends()
    ensemble = LLMEnsemble(backends, selection_seed=7, role_routes=ROUTES)
    _drive(ensemble)
    ensemble.generate("evolve prompt", role="meta_prompt")

    assert {role for role in backends[0].roles + backends[1].roles} == {"mutation"}
    assert set(backends[2].roles) == {"critique"}
    assert set(backends[3].roles + backends[4].roles) == {
        "feedback:correctness",
        "feedback:style",
    }
    assert backends[5].roles == ["meta_prompt"]
    for record in ensemble.call_history:
        allowed = ROUTES[route_family(record["role"])]["backends"]
        assert record["backend_idx"] in allowed
        assert record["role_route"]["schema"] == ROLE_ROUTE_RECORD_SCHEMA
        assert record["role_route"]["route_role"] == route_family(record["role"])
        assert record["backend_metadata"] == {} or isinstance(record["backend_metadata"], dict)
        assert record["backend_name"] == f"fake-{record['backend_idx']}"


def test_unrouted_role_keeps_the_shared_ensemble():
    backends = _backends(3)
    ensemble = LLMEnsemble(
        backends,
        selection_seed=3,
        role_routes={"critique": {"backends": [2]}},
    )
    for step in range(3):
        ensemble.generate(f"m {step}", role="mutation")
    assert sorted(set(backends[0].roles + backends[1].roles + backends[2].roles)) == [
        "mutation"
    ]
    assert len(backends[2].roles) >= 1  # mutation may still use every backend
    assert all("role_route" not in record for record in ensemble.call_history)


def test_weighted_route_is_deterministic_and_seeded():
    def picks(seed: int) -> list[int]:
        ensemble = LLMEnsemble(
            _backends(),
            selection_seed=seed,
            role_routes={"feedback": {"backends": [3, 4], "weights": [3.0, 1.0]}},
        )
        return [ensemble.generate("g", role="feedback:x")[1] for _ in range(40)]

    first = picks(11)
    assert first == picks(11)
    assert first != picks(12)
    assert set(first) == {3, 4}
    # 3:1 weights favour backend 3 (expected 30 of 40).
    assert first.count(3) > first.count(4)


def test_weighted_draw_index_matches_pinned_values():
    draws = [weighted_draw_index(5, "feedback", n, [1.0, 1.0, 2.0]) for n in range(12)]
    assert draws == _PINNED_DRAWS
    assert all(0 <= index < 3 for index in draws)


_PINNED_DRAWS = [2, 2, 2, 0, 0, 2, 2, 2, 2, 2, 1, 1]


def test_route_fallback_and_limits_are_independent():
    backends = _backends(4, failing=(0, 2))
    ensemble = LLMEnsemble(
        backends,
        fallback=True,
        role_routes={
            "mutation": {"backends": [0, 1]},
            "critique": {"backends": [2, 3], "fallback": False},
            "meta_prompt": {"backends": [1], "max_calls": 1},
        },
        selection_seed=1,
    )
    # Mutation falls back from the failing backend 0 to backend 1.
    text, idx = ensemble.generate("m", role="mutation")
    assert idx == 1 and text.startswith("fake-1:mutation")
    # Critique opts out of fallback; when it picks failing backend 2 it raises.
    with pytest.raises(RuntimeError, match="fake-2 scripted failure"):
        for _ in range(4):
            ensemble.generate("c", role="critique")
    assert backends[3].roles.count("critique") + backends[2].roles.count("critique") >= 1
    assert all(
        record["will_fallback"] is False
        for record in ensemble.call_history
        if record["role"] == "critique"
    )
    ensemble.generate("p", role="meta_prompt")
    with pytest.raises(LLMRoleCallLimitError, match=r"llm_role_routes\[meta_prompt\]"):
        ensemble.generate("p", role="meta_prompt")


def test_feedback_route_limit_counts_every_grader():
    ensemble = LLMEnsemble(
        _backends(2),
        role_routes={"feedback": {"backends": [1], "max_calls": 2}},
    )
    ensemble.generate("a", role="feedback:a")
    ensemble.generate("b", role="feedback:b")
    with pytest.raises(LLMRoleCallLimitError, match="exhausted before feedback:c"):
        ensemble.generate("c", role="feedback:c")


def test_role_scoped_rewards_stay_isolated_per_role():
    ensemble = LLMEnsemble(
        _backends(4),
        role_scheduler_scope="role_scoped",
        reward_accounted_roles=["mutation", "critique"],
        selection_seed=2,
        role_routes={
            "mutation": {"backends": [0, 1]},
            "critique": {"backends": [2, 3], "weights": [1.0, 1.0]},
        },
    )
    for _ in range(4):
        _, idx = ensemble.generate("m", role="mutation")
        ensemble.record_reward(idx, 1.0, ensemble.last_call["id"])
        _, idx = ensemble.generate("c", role="critique")
        ensemble.record_reward(idx, 0.5, ensemble.last_call["id"])
    state = ensemble.scheduler_state["role_scheduler_state"]
    assert state["mutation"]["counts"][2:] == [0, 0]
    assert state["critique"]["counts"][:2] == [0, 0]
    assert sum(state["mutation"]["wins"]) == pytest.approx(4.0)
    assert sum(state["critique"]["wins"]) == pytest.approx(2.0)
    assert state["mutation"]["total"] == 4 and state["critique"]["total"] == 4


def test_summary_reports_per_role_usage_and_selections():
    ensemble = LLMEnsemble(_backends(), selection_seed=7, role_routes=ROUTES)
    _drive(ensemble, rounds=2)
    summary = ensemble.role_routing_summary
    assert summary["evidence_scope"] == "offline_routing_only_not_live_model_verification"
    assert summary["selections_by_role"]["critique"] == [0, 0, 2, 0, 0, 0]
    assert sum(summary["selections_by_role"]["feedback"]) == 4
    assert summary["logical_calls_by_role"] == {
        "critique": 2,
        "feedback:correctness": 2,
        "feedback:style": 2,
        "mutation": 2,
    }
    assert set(summary["role_accounting"]) == set(summary["logical_calls_by_role"])
    assert LLMEnsemble(_backends(2)).role_routing_summary is None


# --- snapshot and resume -----------------------------------------------------


def test_routing_state_survives_snapshot_and_restore():
    reference = LLMEnsemble(_backends(), selection_seed=9, role_routes=ROUTES)
    _drive(reference, rounds=3)
    snapshot = json.loads(json.dumps(reference.scheduler_state))
    assert snapshot["role_routing_state"]["schema"] == ROLE_ROUTING_STATE_SCHEMA

    resumed = LLMEnsemble(_backends(), selection_seed=9, role_routes=ROUTES)
    resumed.restore_scheduler_state(snapshot)
    assert resumed.scheduler_state["role_routing_state"] == snapshot["role_routing_state"]
    assert resumed.reward_state_fingerprint == reference.reward_state_fingerprint

    expected = [reference.generate("g", role="feedback:x")[1] for _ in range(10)]
    actual = [resumed.generate("g", role="feedback:x")[1] for _ in range(10)]
    assert actual == expected


def test_restore_refuses_mismatched_routes_and_unrouted_ensembles():
    source = LLMEnsemble(_backends(), selection_seed=9, role_routes=ROUTES)
    _drive(source, rounds=1)
    snapshot = source.scheduler_state

    changed = dict(ROUTES, feedback={"backends": [3, 4], "weights": [1.0, 1.0]})
    with pytest.raises(RoleRoutingStateError, match="different role routes"):
        LLMEnsemble(_backends(), selection_seed=9, role_routes=changed).restore_scheduler_state(
            snapshot
        )
    with pytest.raises(RoleRoutingStateError, match="seed does not match"):
        LLMEnsemble(_backends(), selection_seed=10, role_routes=ROUTES).restore_scheduler_state(
            snapshot
        )
    with pytest.raises(RoleRoutingStateError, match="without role routes"):
        LLMEnsemble(_backends(), selection_seed=9).restore_scheduler_state(snapshot)

    corrupt = json.loads(json.dumps(snapshot))
    corrupt["role_routing_state"]["selections_by_role"]["critique"] = [1, 2]
    with pytest.raises(RoleRoutingStateError, match="non-negative counts"):
        LLMEnsemble(_backends(), selection_seed=9, role_routes=ROUTES).restore_scheduler_state(
            corrupt
        )


@pytest.mark.parametrize("invalid", ["draw", "selection", "seed", "digest", "unrouted"])
def test_rejected_routing_restore_preserves_scheduler_and_route_limit(invalid):
    routes = {"mutation": {"backends": [0], "max_calls": 1}}
    ensemble = LLMEnsemble(_backends(2), selection_seed=9, role_routes=routes)
    fresh = ensemble.scheduler_state
    ensemble.generate("first", role="mutation")
    before = ensemble.scheduler_state
    routing = fresh["role_routing_state"]
    if invalid == "draw":
        routing["draws_by_role"]["mutation"] = 1
    elif invalid == "selection":
        routing["selections_by_role"]["mutation"][1] = 1
    elif invalid == "seed":
        routing["seed"] = 10
    elif invalid == "digest":
        routing["routes_sha256"] = "0" * 64
    else:
        fresh["role_routing_state"] = LLMEnsemble(
            _backends(2), selection_seed=9, role_routes=routes
        ).scheduler_state["role_routing_state"]
        ensemble = LLMEnsemble(_backends(2), selection_seed=9, max_calls_by_role={"mutation": 1})
        ensemble.generate("first", role="mutation")
        before = ensemble.scheduler_state

    with pytest.raises(RoleRoutingStateError):
        ensemble.restore_scheduler_state(fresh)
    assert ensemble.scheduler_state == before
    with pytest.raises(LLMRoleCallLimitError):
        ensemble.generate("second", role="mutation")


# --- back-compatibility goldens ------------------------------------------------

LEGACY_SCHEDULER_FIELDS = {
    "counts",
    "wins",
    "total",
    "unrewarded_success_call_ids",
    "rewarded_call_ids",
    "call_history_retention",
    "reward_accounting_policy",
    "role_scheduler_scope",
    "role_accounting",
    "role_scheduler_state",
    "role_call_limits",
    "role_backend_policy",
    "provider_failure_policy_state",
    "selection_seed_state",
}


_TIMING_KEYS = frozenset({"latency_sec", "wall_clock_seconds"})


def _scrub_timing(value):
    if isinstance(value, dict):
        return {k: _scrub_timing(v) for k, v in value.items() if k not in _TIMING_KEYS}
    if isinstance(value, list):
        return [_scrub_timing(item) for item in value]
    return value


def _legacy_digest(**kwargs) -> str:
    """sha256 over scheduler state plus call records, minus wall-clock timing."""
    ensemble = LLMEnsemble(_backends(3), selection_seed=21, **kwargs)
    for step in range(5):
        _, idx = ensemble.generate(f"mutate {step}", role="mutation")
        ensemble.record_reward(idx, 1.0 if idx == 1 else 0.0, ensemble.last_call["id"])
        ensemble.generate(f"grade {step}", role="feedback:correctness")
        ensemble.generate(f"meta {step}", role="meta_prompt")
    records = [
        {key: value for key, value in record.items() if key != "latency_sec"}
        for record in ensemble.call_history
    ]
    payload = _scrub_timing(
        {"scheduler_state": ensemble.scheduler_state, "records": records}
    )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Pinned against origin/main before #362 landed (same script, no role routes).
_LEGACY_GOLDEN = "e91b47416561a686c9f809259cde15295abb51fc1a440d9542355ed4a0da9ed8"  # pragma: allowlist secret


def test_no_routes_is_byte_identical_to_the_shared_ensemble():
    assert _legacy_digest() == _LEGACY_GOLDEN
    assert _legacy_digest(role_routes=None) == _LEGACY_GOLDEN
    assert _legacy_digest(role_routes={}) == _LEGACY_GOLDEN


def test_no_routes_keeps_the_legacy_snapshot_and_record_shape():
    ensemble = LLMEnsemble(_backends(2), selection_seed=1)
    ensemble.generate("x", role="mutation")
    assert set(ensemble.scheduler_state) == LEGACY_SCHEDULER_FIELDS
    assert "role_route" not in ensemble.last_call


# --- config wiring -------------------------------------------------------------


def _codex_specs(count: int) -> list[dict]:
    return [{"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}] * count


def test_config_validates_and_normalizes_role_routes():
    config = Config(
        backends=_codex_specs(3),
        llm_role_routes={
            "feedback": {"backends": [1, 2], "weights": [2, 1]},
            "critique": {"backends": [0], "fallback": False},
        },
    )
    assert config.llm_role_routes == {
        "critique": {"backends": [0], "fallback": False},
        "feedback": {"backends": [1, 2], "weights": [2.0, 1.0]},
    }
    assert Config(backends=_codex_specs(1)).llm_role_routes == {}


@pytest.mark.parametrize(
    "routes, cause",
    [
        ({"analysis": {"backends": [0]}}, UnknownLLMRoleError),
        ({"feedback": {"backends": [0], "weights": [0]}}, InvalidRoleRouteWeightError),
        ({"critique": {"backends": [5]}}, InvalidRoleRouteError),
    ],
)
def test_config_rejects_invalid_routes_with_typed_cause(routes, cause):
    with pytest.raises(ConfigError) as excinfo:
        Config(backends=_codex_specs(2), llm_role_routes=routes)
    assert isinstance(excinfo.value.__cause__, cause)


def test_config_rejects_route_shadowing_role_backend_indices():
    with pytest.raises(ConfigError, match="configure each role in one place"):
        Config(
            backends=_codex_specs(2),
            llm_role_backend_indices={"critique": [0]},
            llm_role_routes={"critique": {"backends": [1]}},
        )


def test_build_llm_passes_role_routes(monkeypatch):
    import libreevolve.llm.backend_registry as registry

    def fake_registry(specs, **_kwargs):
        return _backends(len(specs)), [{} for _ in specs]

    monkeypatch.setattr(registry, "build_registry_backends", fake_registry)
    config = Config(
        backends=_codex_specs(2),
        llm_role_routes={"critique": {"backends": [1]}},
    )
    ensemble = build_llm(config)
    assert ensemble.scheduler_state["role_routing_state"]["draws_by_role"] == {"critique": 0}
    unrouted = build_llm(Config(backends=_codex_specs(2)))
    assert "role_routing_state" not in unrouted.scheduler_state


def test_planner_and_mutation_use_independent_routes_and_limit():
    backends = _backends(2)
    ensemble = LLMEnsemble(backends, role_routes={
        "planner": {"backends": [0], "max_calls": 1},
        "mutation": {"backends": [1]},
    })
    assert ensemble.generate("plan", role="planner:strategy")[1] == 0
    assert ensemble.generate("edit", role="mutation")[1] == 1
    before = ensemble.scheduler_state
    history = list(ensemble.call_history)
    with pytest.raises(LLMRoleCallLimitError, match="exhausted"):
        ensemble.generate("again", role="planner")
    assert ensemble.scheduler_state == before
    assert ensemble.call_history == history
    assert backends[0].roles == ["planner:strategy"]
    assert backends[1].roles == ["mutation"]
    assert ensemble.generate("edit again", role="mutation")[1] == 1


def test_planner_fallback_stays_within_route():
    backends = _backends(2, failing=(0,))
    ensemble = LLMEnsemble(backends, fallback=False, role_routes={
        "planner": {"backends": [0, 1], "fallback": True},
        "mutation": {"backends": [1]},
    })
    assert ensemble.generate("plan", role="planner")[1] == 1
    assert [backend.roles for backend in backends] == [["planner"], ["planner"]]
    assert [record["backend_idx"] for record in ensemble.call_history] == [0, 1]


@pytest.mark.parametrize("index", [-1, 2, True, 0.5])
def test_planner_rejects_invalid_backend_indices(index):
    with pytest.raises(InvalidRoleRouteError):
        LLMEnsemble(_backends(2), role_routes={"planner": {"backends": [index]}})


def test_planner_weighted_snapshot_restores_draws_and_rejects_changed_route():
    routes = {"planner": {"backends": [0, 1], "weights": [3, 1]},
              "mutation": {"backends": [1]}}
    def make(seed=11, configured=routes):
        return LLMEnsemble(_backends(2), selection_seed=seed, role_routes=configured)

    source = make()
    initial = [source.generate("plan", role="planner")[1] for _ in range(12)]
    snapshot = json.loads(json.dumps(source.scheduler_state))
    resumed = make()
    resumed.restore_scheduler_state(snapshot)
    assert resumed.scheduler_state["role_routing_state"] == snapshot["role_routing_state"]
    expected = [source.generate("plan", role="planner")[1] for _ in range(28)]
    assert [resumed.generate("plan", role="planner")[1] for _ in range(28)] == expected
    same = make()
    assert [same.generate("plan", role="planner")[1] for _ in range(40)] == initial + expected
    different = make(seed=12)
    assert [different.generate("plan", role="planner")[1] for _ in range(40)] != initial + expected
    assert set(initial + expected) == {0, 1}
    changed = make(configured={"planner": {"backends": [1]}, "mutation": {"backends": [1]}})
    with pytest.raises(RoleRoutingStateError, match="different role routes"):
        changed.restore_scheduler_state(snapshot)


def test_existing_weighted_routes_keep_digest_and_sequence():
    # Captured before planner became a routable family.
    routes = {
        "mutation": {"backends": [0, 1], "weights": [3, 1]},
        "critique": {"backends": [2]},
    }
    ensemble = LLMEnsemble(_backends(3), selection_seed=21, role_routes=routes)
    assert ensemble.scheduler_state["role_routing_state"]["routes_sha256"] == (
        "7a6d986ab7c31d8c64a95f176401f40165740457a0b096ec791419b827c1ea54"  # pragma: allowlist secret
    )
    assert [ensemble.generate("x", role="mutation")[1] for _ in range(20)] == [
        0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 1, 0,
    ]
