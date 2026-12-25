"""Offline tests for the fast/strong breadth-depth ensemble scheduler (#290).

Every backend here is a simulated model: nothing calls a provider, and a
fixture makes any socket connection attempt fail the test. Simulated rewards
come from a SHA-256 stream, never from process-global random state.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import socket
from types import SimpleNamespace

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.llm.bandit_policies import (
    BANDIT_POLICY_STATE_SCHEMA,
    COUNTER_RNG_POLICY,
    DEFAULT_LANE_QUOTAS,
    ENSEMBLE_STRATEGIES,
    FAST_LANE,
    LANE_TELEMETRY_SCHEMA,
    STRONG_LANE,
    UNCLASSIFIED_LANE,
    BanditPolicy,
    CounterRng,
    LaneTelemetry,
    classify_lane,
    relative_cost_weights,
    validate_lane_quotas,
)
from libreevolve.llm.ensemble import (
    LLMEnsemble,
    _bandit_seed_from_config,
    validate_scheduler_state_snapshot,
)

POLICY_CASES = (
    ("sliding_ucb", {}),
    ("sliding_ucb", {"bandit_discount": 0.9}),
    ("thompson", {}),
    ("thompson", {"bandit_discount": 0.9}),
    ("lane_schedule", {}),
)
FAST_STRONG_METADATA = [
    {"cost": 1.0, "depth": 1.0, "model_lane": "fast"},
    {"cost": 1.0, "depth": 1.0, "model_lane": "fast"},
    {"cost": 4.0, "depth": 3.0, "model_lane": "strong"},
    {"cost": 6.0, "depth": 4.0, "model_lane": "strong"},
]


class SimulatedModel:
    """Simulated backend; optionally fails on listed call numbers."""

    def __init__(self, name: str, *, fail_calls: set[int] | None = None, usage: dict | None = None):
        self._name = name
        self.fail_calls = set(fail_calls or ())
        self.calls = 0
        self.provider_response_metadata = {} if usage is None else {"usage": dict(usage)}

    @property
    def name(self) -> str:
        return self._name

    def generate(self, prompt: str, **kwargs) -> str:
        self.calls += 1
        if self.calls in self.fail_calls:
            raise RuntimeError(f"simulated failure from {self._name}")
        return f"response {self.calls} from {self._name}"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("breadth-depth scheduler tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def uniform(*parts: object) -> float:
    digest = hashlib.sha256(":".join(map(str, parts)).encode("ascii")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def golden_reward(step: int, idx: int) -> float:
    return ((step * 7 + idx * 3) % 5) / 4.0


def drive(ensemble: LLMEnsemble, steps: int, *, start: int = 0, role: str = "mutation") -> list[int]:
    selections = []
    for step in range(start, start + steps):
        _, idx = ensemble.generate(f"prompt {step}", role=role)
        selections.append(idx)
        ensemble.record_reward(idx, golden_reward(step, idx), ensemble.last_call["id"])
    return selections


def four_models() -> list[SimulatedModel]:
    return [
        SimulatedModel("a"),
        SimulatedModel("b", fail_calls={3}),
        SimulatedModel("c"),
        SimulatedModel("d"),
    ]


def steady_models() -> list[SimulatedModel]:
    """Four simulated models that never fail (for exact quota and replay checks)."""
    return [SimulatedModel(name) for name in "abcd"]


# -- golden legacy sequences --------------------------------------------------

# Selection sequences and reward-state fingerprints recorded from main before
# the #290 strategies existed (40 rounds, backend "b" fails its third call).
LEGACY_GOLDEN = {
    "throughput_depth|1234|meta|role_scoped": ("1320133002230022310221323023232310223120", "d1393f78081e92dddae48b4b5a1f23fd22e08dc2ff103a8758b42f68f0ec4393"),  # pragma: allowlist secret
    "throughput_depth|1234|meta|shared": ("1320133002230022310221323023232310223120", "f5bd856dfd2d092e7044c8bc18c553bce3cec9e22c778453e7c5b02d9e7844d6"),  # pragma: allowlist secret
    "throughput_depth|1234|nometa|role_scoped": ("1320130332200022310221332202031130323002", "ff58a574b1ee4bd7df31af108a90a0a0f4131704c32c69799df5ca91fce8009e"),  # pragma: allowlist secret
    "throughput_depth|1234|nometa|shared": ("1320130332200022310221332202031130323002", "1438a7683f5b4529c5cdab7004f7cffdf23108d4eb346a436d0f4618e954445d"),  # pragma: allowlist secret
    "throughput_depth|None|meta|role_scoped": ("0123320130022300123002211110022220333331", "838ed92a6ea6f5a2de9543cac8b687e2c886521ec781bcd1ec0bcc6a90693328"),  # pragma: allowlist secret
    "throughput_depth|None|meta|shared": ("0123320130022300123002211110022220333331", "5cc5e256c6da36740b420c04d2c35492811223c9d6b2229652919f34a1ea1e87"),  # pragma: allowlist secret
    "throughput_depth|None|nometa|role_scoped": ("0123012302232031133002231200010223102211", "3430049c2eca49c74f1caaeb7c949bb5eadf98548cbecd8637110d39a57efbda"),  # pragma: allowlist secret
    "throughput_depth|None|nometa|shared": ("0123012302232031133002231200010223102211", "1a8c9fa3f1358d3b6c6e13bc86f83d2a67cc6f60c940328c86ade9196b784c10"),  # pragma: allowlist secret
    "ucb1|1234|meta|role_scoped": ("1320130332200022310221332202031130323002", "ff58a574b1ee4bd7df31af108a90a0a0f4131704c32c69799df5ca91fce8009e"),  # pragma: allowlist secret
    "ucb1|1234|meta|shared": ("1320130332200022310221332202031130323002", "1438a7683f5b4529c5cdab7004f7cffdf23108d4eb346a436d0f4618e954445d"),  # pragma: allowlist secret
    "ucb1|1234|nometa|role_scoped": ("1320130332200022310221332202031130323002", "ff58a574b1ee4bd7df31af108a90a0a0f4131704c32c69799df5ca91fce8009e"),  # pragma: allowlist secret
    "ucb1|1234|nometa|shared": ("1320130332200022310221332202031130323002", "1438a7683f5b4529c5cdab7004f7cffdf23108d4eb346a436d0f4618e954445d"),  # pragma: allowlist secret
    "ucb1|None|meta|role_scoped": ("0123012302232031133002231200010223102211", "3430049c2eca49c74f1caaeb7c949bb5eadf98548cbecd8637110d39a57efbda"),  # pragma: allowlist secret
    "ucb1|None|meta|shared": ("0123012302232031133002231200010223102211", "1a8c9fa3f1358d3b6c6e13bc86f83d2a67cc6f60c940328c86ade9196b784c10"),  # pragma: allowlist secret
    "ucb1|None|nometa|role_scoped": ("0123012302232031133002231200010223102211", "3430049c2eca49c74f1caaeb7c949bb5eadf98548cbecd8637110d39a57efbda"),  # pragma: allowlist secret
    "ucb1|None|nometa|shared": ("0123012302232031133002231200010223102211", "1a8c9fa3f1358d3b6c6e13bc86f83d2a67cc6f60c940328c86ade9196b784c10"),  # pragma: allowlist secret
}


@pytest.mark.parametrize("key", sorted(LEGACY_GOLDEN))
def test_legacy_strategies_keep_golden_selection_sequences(key: str) -> None:
    strategy, seed, metadata, scope = key.split("|")
    ensemble = LLMEnsemble(
        four_models(),
        strategy=strategy,
        selection_seed=None if seed == "None" else int(seed),
        backend_metadata=FAST_STRONG_METADATA if metadata == "meta" else None,
        role_scheduler_scope=scope,
    )
    selections = drive(ensemble, 40)
    expected_sequence, expected_fingerprint = LEGACY_GOLDEN[key]
    assert "".join(map(str, selections)) == expected_sequence
    assert ensemble.reward_state_fingerprint["sha256"] == expected_fingerprint


@pytest.mark.parametrize("strategy", ["ucb1", "throughput_depth"])
def test_legacy_strategies_keep_state_and_call_record_shape(strategy: str) -> None:
    ensemble = LLMEnsemble(four_models(), strategy=strategy, backend_metadata=FAST_STRONG_METADATA)
    drive(ensemble, 6)
    assert "bandit_policy_state" not in ensemble.scheduler_state
    assert "bandit_policy" not in ensemble.last_call["scheduler_policy"]
    # Lane telemetry is still reported for legacy strategies.
    report = ensemble.lane_telemetry
    lane_selections = sum(lane["selections"] for lane in report["lanes"].values())
    assert lane_selections == ensemble.total


def test_default_strategy_is_unchanged() -> None:
    assert LLMEnsemble([SimulatedModel("a")]).strategy == "ucb1"
    assert Config().ensemble_strategy == "ucb1"


# -- strategy names and validation -------------------------------------------


def test_all_required_strategies_are_supported() -> None:
    assert {"ucb1", "sliding_ucb", "thompson", "throughput_depth", "lane_schedule"} == set(
        ENSEMBLE_STRATEGIES
    )
    for strategy in sorted(ENSEMBLE_STRATEGIES):
        ensemble = LLMEnsemble(four_models(), strategy=strategy, backend_metadata=FAST_STRONG_METADATA)
        assert len(drive(ensemble, 8)) == 8


def test_config_accepts_new_strategy_names_and_rejects_unknown() -> None:
    for strategy in ("sliding_ucb", "thompson", "lane_schedule"):
        Config(ensemble_strategy=strategy).validate()
    with pytest.raises(ConfigError):
        Config(ensemble_strategy="epsilon_greedy").validate()
    with pytest.raises(ValueError):
        LLMEnsemble([SimulatedModel("a")], strategy="epsilon_greedy")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sliding_window": 0},
        {"sliding_window": True},
        {"bandit_discount": 1.0},
        {"bandit_discount": 0.0},
        {"bandit_discount": float("nan")},
        {"lane_quotas": {}},
        {"lane_quotas": {"fast_breadth": 1.5}},
        {"lane_quotas": {"fast_breadth": 0.0, "strong_depth": 0.0}},
        {"lane_quotas": {"medium": 0.5}},
        {"bandit_seed": -1},
        {"breakthrough_reward_threshold": 0.0},
    ],
)
def test_invalid_policy_options_are_rejected(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        LLMEnsemble(four_models(), strategy="lane_schedule", **kwargs)


def test_lane_classification_and_quota_defaults() -> None:
    assert classify_lane({"model_lane": "Fast"}) == FAST_LANE
    assert classify_lane({"role": "strong-depth"}) == STRONG_LANE
    assert classify_lane({"model_lane": "medium"}) == UNCLASSIFIED_LANE
    assert classify_lane({}) == UNCLASSIFIED_LANE
    assert dict(DEFAULT_LANE_QUOTAS) == {FAST_LANE: 0.8, STRONG_LANE: 0.2}
    assert validate_lane_quotas({"strong_depth": 1}) == {STRONG_LANE: 1.0}


# -- cost-normalized rewards ---------------------------------------------------


def test_relative_cost_weights_normalize_to_cheapest_backend() -> None:
    weights = relative_cost_weights(
        [{"cost": 2.0}, {"cost": 8.0}, {}, {"cost_usd_per_million_tokens": 4.0}, {"cost": "x"}]
    )
    assert weights == [2.0, 8.0, 1.0, 4.0, 1.0]
    assert relative_cost_weights([{"cost": 0.0}, {"cost": 1.0}])[0] == 1.0


@pytest.mark.parametrize("strategy", ["sliding_ucb", "thompson", "lane_schedule"])
def test_equal_rewards_favor_the_cheaper_backend(strategy: str) -> None:
    metadata = [{"cost": 1.0, "model_lane": "fast"}, {"cost": 4.0, "model_lane": "fast"}]
    ensemble = LLMEnsemble(
        [SimulatedModel("cheap"), SimulatedModel("dear")],
        strategy=strategy,
        backend_metadata=metadata,
        explore_coeff=0.2,
    )
    selections = []
    for step in range(60):
        _, idx = ensemble.generate(f"p{step}")
        selections.append(idx)
        ensemble.record_reward(idx, 0.5, ensemble.last_call["id"])
    assert selections[20:].count(0) > 3 * selections[20:].count(1)
    record = ensemble.last_call["scheduler_policy"]["bandit_policy"]
    assert record["cost_weights"] == [1.0, 4.0]
    assert record["cost_normalization"] == "metadata_cost_relative_to_cheapest_backend_v1"


# -- lane schedule quotas --------------------------------------------------------


def test_lane_schedule_enforces_default_80_20_quota() -> None:
    ensemble = LLMEnsemble(steady_models(), strategy="lane_schedule", backend_metadata=FAST_STRONG_METADATA)
    selections = drive(ensemble, 50)
    lanes = [FAST_STRONG_METADATA[idx]["model_lane"] for idx in selections]
    # The four untried warm-up pulls run first; the deficit scheduler then
    # restores the quota exactly over every five later selections.
    assert lanes.count("strong") == 10
    for block in range(10, 50, 5):
        assert lanes[block : block + 5].count("strong") == 1
    report = ensemble.lane_telemetry
    assert report["lanes"][STRONG_LANE]["target_quota"] == 0.2
    assert report["lanes"][STRONG_LANE]["selection_share"] == pytest.approx(0.2)
    assert report["lanes"][FAST_LANE]["selection_share"] == pytest.approx(0.8)


def test_lane_schedule_honours_custom_quotas_and_falls_back_without_lane() -> None:
    ensemble = LLMEnsemble(
        four_models(),
        strategy="lane_schedule",
        backend_metadata=FAST_STRONG_METADATA,
        lane_quotas={"fast_breadth": 0.5, "strong_depth": 0.5},
    )
    lanes = [FAST_STRONG_METADATA[idx]["model_lane"] for idx in drive(ensemble, 40)]
    assert lanes.count("strong") == 20

    unclassified = LLMEnsemble(four_models(), strategy="lane_schedule")
    assert sorted(set(drive(unclassified, 20))) == [0, 1, 2, 3]

    policy = BanditPolicy("lane_schedule", FAST_STRONG_METADATA, seed=0)
    assert policy.choose_lane("global", [0, 1]) == FAST_LANE
    assert policy.choose_lane("global", [2]) == STRONG_LANE


# -- lane telemetry ----------------------------------------------------------


def test_lane_telemetry_tracks_throughput_tokens_cost_and_breakthroughs() -> None:
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    metadata = [
        {"cost": 1.0, "model_lane": "fast", "cost_usd_per_million_tokens": 1.0},
        {"cost": 5.0, "model_lane": "strong", "cost_usd_per_million_tokens": 10.0},
    ]
    ensemble = LLMEnsemble(
        [SimulatedModel("fast", fail_calls={2}, usage=usage), SimulatedModel("strong", usage=usage)],
        strategy="lane_schedule",
        backend_metadata=metadata,
        lane_quotas={"fast_breadth": 0.5, "strong_depth": 0.5},
        breakthrough_reward_threshold=0.9,
    )
    rewards = {0: [0.0, 0.3, 0.0, 0.0], 1: [1.0, 0.0, 0.95, 0.2]}
    for step in range(8):
        _, idx = ensemble.generate(f"p{step}")
        reward_list = rewards[idx]
        ensemble.record_reward(idx, reward_list.pop(0) if reward_list else 0.0, ensemble.last_call["id"])
    report = ensemble.lane_telemetry
    assert report["schema"] == LANE_TELEMETRY_SCHEMA
    fast = report["lanes"][FAST_LANE]
    strong = report["lanes"][STRONG_LANE]
    assert fast["failures"] == 1
    assert fast["calls"] == fast["successes"] + 1
    assert strong["failures"] == 0
    assert strong["total_tokens"] == 120 * strong["successes"]
    assert strong["input_tokens"] == 100 * strong["successes"]
    assert strong["cost_microusd"] > fast["cost_microusd"] > 0
    assert strong["cost_microusd_per_success"] > fast["cost_microusd_per_success"]
    assert strong["breakthroughs"] == 2
    assert strong["breakthrough_rate"] > fast["breakthrough_rate"] == 0.0
    assert strong["admission_rate"] == 0.75
    assert fast["admission_rate"] == 0.25
    assert strong["throughput_successes_per_second"] is not None
    # Telemetry is persisted with the policy state and survives restore.
    state = ensemble.scheduler_state
    clone = LLMEnsemble(
        [SimulatedModel("fast"), SimulatedModel("strong")],
        strategy="lane_schedule",
        backend_metadata=metadata,
        lane_quotas={"fast_breadth": 0.5, "strong_depth": 0.5},
        breakthrough_reward_threshold=0.9,
    )
    clone.restore_scheduler_state(state)
    assert clone.lane_telemetry["lanes"] == report["lanes"]


def test_lane_telemetry_ignores_malformed_records() -> None:
    telemetry = LaneTelemetry([{"model_lane": "fast"}])
    telemetry.observe_call_record({"backend_idx": 7, "status": "ok"})
    telemetry.observe_call_record({"backend_idx": True, "status": "ok"})
    telemetry.observe_call_record(
        {"backend_idx": 0, "status": "ok", "usage": {"total_tokens": -5}, "latency_sec": float("nan")}
    )
    lane = telemetry.report()["lanes"][FAST_LANE]
    assert lane["calls"] == 1
    assert lane["total_tokens"] == 0
    assert lane["throughput_successes_per_second"] is None


# -- determinism and replay ----------------------------------------------------


def test_counter_rng_is_seeded_and_cross_platform_stable() -> None:
    rng = CounterRng(5)
    first = [rng.uniform() for _ in range(3)]
    assert rng.snapshot() == {"policy": COUNTER_RNG_POLICY, "seed": 5, "draws": 3}
    replay = CounterRng(5)
    assert [replay.uniform() for _ in range(3)] == first
    assert all(0.0 <= value < 1.0 for value in first)
    resumed = CounterRng(5, draws=2)
    assert resumed.uniform() == first[2]
    assert CounterRng(6).uniform() != first[0]
    normal = CounterRng(9).standard_normal()
    assert -6.0 <= normal <= 6.0


@pytest.mark.parametrize(("strategy", "kwargs"), POLICY_CASES)
def test_policy_strategies_replay_identically_from_seed(strategy: str, kwargs: dict) -> None:
    def run(seed: int) -> list[int]:
        ensemble = LLMEnsemble(
            four_models(),
            strategy=strategy,
            backend_metadata=FAST_STRONG_METADATA,
            bandit_seed=seed,
            selection_seed=3,
            **kwargs,
        )
        return drive(ensemble, 40)

    assert run(11) == run(11)


def test_thompson_uses_only_the_recorded_seeded_rng() -> None:
    random.seed(1)
    global_state = random.getstate()
    ensemble = LLMEnsemble(
        four_models(), strategy="thompson", backend_metadata=FAST_STRONG_METADATA, bandit_seed=11
    )
    selections = drive(ensemble, 30)
    assert random.getstate() == global_state
    rng = ensemble.scheduler_state["bandit_policy_state"]["rng"]
    assert rng["policy"] == COUNTER_RNG_POLICY
    assert rng["seed"] == 11
    # Twelve uniforms per eligible arm per post-warm-up Thompson draw.
    assert rng["draws"] > 0 and rng["draws"] % 12 == 0
    other_seeds = {
        tuple(
            drive(
                LLMEnsemble(
                    four_models(),
                    strategy="thompson",
                    backend_metadata=FAST_STRONG_METADATA,
                    bandit_seed=seed,
                ),
                30,
            )
        )
        for seed in range(6)
    }
    # Different seeds give different Thompson draws, hence different runs.
    assert len(other_seeds) > 1
    assert len(selections) == 30


def test_bandit_seed_defaults_to_selection_seed_then_zero() -> None:
    seeded = LLMEnsemble(four_models(), strategy="thompson", selection_seed=77)
    assert seeded.scheduler_state["bandit_policy_state"]["rng"]["seed"] == 77
    unseeded = LLMEnsemble(four_models(), strategy="thompson")
    assert unseeded.scheduler_state["bandit_policy_state"]["rng"]["seed"] == 0
    assert _bandit_seed_from_config(SimpleNamespace(seed=42)) == 42
    assert _bandit_seed_from_config(SimpleNamespace(seed=-1)) == 2**63 - 1
    assert _bandit_seed_from_config(SimpleNamespace(seed=True)) is None
    assert _bandit_seed_from_config(SimpleNamespace()) is None


@pytest.mark.parametrize(("strategy", "kwargs"), POLICY_CASES)
def test_snapshot_restore_resumes_identically(strategy: str, kwargs: dict) -> None:
    def make() -> LLMEnsemble:
        return LLMEnsemble(
            steady_models(),
            strategy=strategy,
            backend_metadata=FAST_STRONG_METADATA,
            bandit_seed=21,
            sliding_window=8,
            **kwargs,
        )

    uninterrupted = make()
    full = drive(uninterrupted, 50)

    first = make()
    head = drive(first, 25)
    snapshot = json.loads(json.dumps(first.scheduler_state))
    validate_scheduler_state_snapshot(snapshot, 4)
    assert snapshot["bandit_policy_state"]["schema"] == BANDIT_POLICY_STATE_SCHEMA
    resumed = make()
    resumed.restore_scheduler_state(snapshot)
    assert resumed.reward_state_fingerprint == first.reward_state_fingerprint
    tail = drive(resumed, 25, start=25)
    assert head + tail == full
    assert resumed.reward_state_fingerprint == uninterrupted.reward_state_fingerprint


def test_fingerprint_covers_bandit_state_for_policy_strategies() -> None:
    first = LLMEnsemble(four_models(), strategy="thompson", bandit_seed=1)
    second = LLMEnsemble(four_models(), strategy="thompson", bandit_seed=2)
    assert first.reward_state_fingerprint != second.reward_state_fingerprint


def test_sliding_window_ages_out_old_evidence() -> None:
    policy = BanditPolicy("sliding_ucb", [{}, {}], seed=0, sliding_window=4)
    for step in range(6):
        policy.observe_pull("global", 0, f"c{step}")
        policy.observe_reward(0, f"c{step}", 1.0)
    window = policy.owner_state("global")["window"]
    assert [entry[1] for entry in window] == ["c2", "c3", "c4", "c5"]
    # Backend 1 has no evidence inside the window, so it is explored next.
    assert (
        policy.select(
            owner="global",
            eligible=[0, 1],
            counts=[6, 3],
            wins=[6.0, 3.0],
            total=10,
            explore_coeff=1.0,
            tie_break=lambda c: c[0],
        )
        == 1
    )


def test_discounted_rewards_decay_with_age() -> None:
    policy = BanditPolicy("sliding_ucb", [{}, {}], seed=0, discount=0.5)
    policy.observe_pull("global", 0, "late")
    policy.observe_pull("global", 1, "x")
    policy.observe_pull("global", 1, "y")
    policy.observe_reward(0, "late", 1.0)
    state = policy.owner_state("global")
    assert state["discounted_counts"] == [0.25, 1.5]
    assert state["discounted_wins"] == [0.25, 0.0]
    assert state["pending"] == {"x": [1, 2], "y": [1, 3]}


# -- restore validation --------------------------------------------------------


def policy_snapshot(strategy: str = "sliding_ucb", **kwargs) -> dict:
    ensemble = LLMEnsemble(four_models(), strategy=strategy, backend_metadata=FAST_STRONG_METADATA, **kwargs)
    drive(ensemble, 12)
    return copy.deepcopy(ensemble.scheduler_state)


def test_restore_rejects_mismatched_policy_configuration() -> None:
    snapshot = policy_snapshot(sliding_window=16)
    other = LLMEnsemble(
        four_models(), strategy="sliding_ucb", backend_metadata=FAST_STRONG_METADATA, sliding_window=8
    )
    with pytest.raises(ValueError, match="does not match"):
        other.restore_scheduler_state(snapshot)
    legacy = LLMEnsemble(four_models(), strategy="ucb1", backend_metadata=FAST_STRONG_METADATA)
    with pytest.raises(ValueError, match="cannot restore"):
        legacy.restore_scheduler_state(snapshot)


def test_policy_strategy_restores_legacy_snapshot_with_fresh_policy_state() -> None:
    legacy = LLMEnsemble(four_models(), strategy="ucb1", backend_metadata=FAST_STRONG_METADATA)
    drive(legacy, 6)
    policy = LLMEnsemble(four_models(), strategy="sliding_ucb", backend_metadata=FAST_STRONG_METADATA)
    policy.restore_scheduler_state(legacy.scheduler_state)
    assert policy.scheduler_state["counts"] == legacy.scheduler_state["counts"]
    assert policy.scheduler_state["bandit_policy_state"]["owners"] == {}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(schema="other"),
        lambda s: s.update(extra=1),
        lambda s: s["rng"].update(draws=-1),
        lambda s: s["rng"].update(policy="mt19937"),
        lambda s: s["config"].update(strategy="ucb1"),
        lambda s: s["owners"]["global"].update(pulls=-1),
        lambda s: s["owners"]["global"]["window"].append([9, None, 0.0]),
        lambda s: s["owners"]["global"]["window"].__setitem__(0, [0, None, -1.0]),
        lambda s: s["owners"]["global"].update(discounted_counts=[0.0]),
        lambda s: s["owners"]["global"]["lane_selections"].update(fast_breadth=999),
        lambda s: s["owners"]["global"]["pending"].update(bad=[0, 0]),
        lambda s: s["owners"].update({"": s["owners"]["global"]}),
        lambda s: s["lane_telemetry"].pop("unclassified"),
        lambda s: s["lane_telemetry"]["fast_breadth"].update(calls=-1),
    ],
)
def test_malformed_bandit_policy_state_is_rejected(mutate) -> None:
    snapshot = policy_snapshot(bandit_discount=0.9)
    mutate(snapshot["bandit_policy_state"])
    with pytest.raises(ValueError):
        validate_scheduler_state_snapshot(snapshot, 4)


# -- role-scoped owners --------------------------------------------------------


def test_role_scoped_policy_state_is_owned_by_role() -> None:
    ensemble = LLMEnsemble(
        four_models(),
        strategy="lane_schedule",
        backend_metadata=FAST_STRONG_METADATA,
        role_scheduler_scope="role_scoped",
    )
    drive(ensemble, 10)
    owners = ensemble.scheduler_state["bandit_policy_state"]["owners"]
    assert set(owners) == {"mutation"}
    assert owners["mutation"]["selections"] == 11  # one fallback after the scripted failure


# -- simulated non-stationary benchmark ------------------------------------------

EASY_STEPS = 400
HARD_STEPS = 200
# Success probabilities per stage for (fast, strong). The fast model wins the
# easy stage; the strong model wins once the stages get harder.
STAGE_SUCCESS = {"easy": (0.8, 0.4), "hard": (0.2, 0.5)}
BENCHMARK_METADATA = [
    {"cost": 1.0, "model_lane": "fast"},
    {"cost": 1.5, "model_lane": "strong"},
]


def run_nonstationary_benchmark(strategy: str, **kwargs) -> dict:
    ensemble = LLMEnsemble(
        [SimulatedModel("fast"), SimulatedModel("strong")],
        strategy=strategy,
        backend_metadata=BENCHMARK_METADATA,
        selection_seed=7,
        max_call_history=64,
        **kwargs,
    )
    selections = []
    for step in range(EASY_STEPS + HARD_STEPS):
        stage = "easy" if step < EASY_STEPS else "hard"
        _, idx = ensemble.generate(f"stage {stage} step {step}")
        selections.append(idx)
        reward = 1.0 if uniform("benchmark", step, idx) < STAGE_SUCCESS[stage][idx] else 0.0
        ensemble.record_reward(idx, reward, ensemble.last_call["id"])
    late_easy = selections[EASY_STEPS // 2 : EASY_STEPS]
    late_hard = selections[EASY_STEPS + HARD_STEPS // 2 :]
    return {
        "late_easy_strong_share": late_easy.count(1) / len(late_easy),
        "late_hard_strong_share": late_hard.count(1) / len(late_hard),
        "lane_telemetry": ensemble.lane_telemetry,
    }


@pytest.fixture(scope="module")
def ucb1_benchmark() -> dict:
    return run_nonstationary_benchmark("ucb1")


@pytest.mark.parametrize(
    ("strategy", "kwargs"),
    [
        ("sliding_ucb", {}),
        ("sliding_ucb", {"bandit_discount": 0.97}),
        ("thompson", {"bandit_discount": 0.97}),
    ],
)
def test_nonstationary_benchmark_adapts_to_strong_model_on_hard_stages(
    strategy: str, kwargs: dict, ucb1_benchmark: dict
) -> None:
    result = run_nonstationary_benchmark(strategy, **kwargs)
    # Breadth first: the cheap fast model carries most of the easy stage.
    assert result["late_easy_strong_share"] <= 0.25
    # Depth later: the scheduler moves to the strong model on hard stages,
    # and does so clearly more than the stationary UCB1 baseline, whose
    # cumulative easy-stage evidence keeps it on the fast model.
    assert result["late_hard_strong_share"] >= 0.6
    assert result["late_hard_strong_share"] >= ucb1_benchmark["late_hard_strong_share"] + 0.2
    lanes = result["lane_telemetry"]["lanes"]
    assert lanes[STRONG_LANE]["admission_rate"] > 0.0
    assert lanes[FAST_LANE]["selections"] + lanes[STRONG_LANE]["selections"] >= (
        EASY_STEPS + HARD_STEPS
    )


def test_nonstationary_benchmark_lane_schedule_holds_quota_across_stages() -> None:
    result = run_nonstationary_benchmark("lane_schedule")
    assert result["late_easy_strong_share"] == pytest.approx(0.2)
    assert result["late_hard_strong_share"] == pytest.approx(0.2)
    lanes = result["lane_telemetry"]["lanes"]
    # The strong lane's admission rate is higher overall because it wins the
    # hard stage, which the per-lane telemetry makes visible.
    assert lanes[STRONG_LANE]["admission_rate"] > 0.0
    assert lanes[FAST_LANE]["selection_share"] == pytest.approx(0.8, abs=0.01)
