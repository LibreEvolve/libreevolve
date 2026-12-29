"""Fast/strong breadth-depth bandit policies for :class:`LLMEnsemble`.

AlphaEvolve (arXiv:2506.13131, Section 2.2) mixes a fast model, which keeps
candidate throughput high (breadth), with a strong model whose rarer
suggestions can produce breakthroughs (depth). This module re-implements that
scheduling idea as offline, replayable bandit policies:

``sliding_ucb``
    Sliding-window UCB (Garivier & Moulines, 2011) over the last
    ``sliding_window`` reward-accounted pulls, or discounted UCB when a
    ``discount`` factor is configured. Old evidence ages out, so the policy can
    follow a model whose usefulness changes as search stages get harder.
``thompson``
    Gaussian Thompson sampling over cost-normalized mean rewards, using
    discounted statistics when ``discount`` is configured. The normal
    draw is an Irwin-Hall sum of twelve uniforms taken from a counter-based
    SHA-256 stream, so a draw is pure IEEE arithmetic and replays identically
    on every platform and Python version.
``lane_schedule``
    Explicit lane quotas (default 80% ``fast_breadth`` / 20% ``strong_depth``)
    enforced by largest-deficit scheduling, with cost-normalized UCB1 inside
    the chosen lane.

The legacy ``ucb1`` and ``throughput_depth`` strategies are not routed through
this module, so their selection sequences are unchanged.

Rewards for the new strategies are cost-normalized: a backend's mean reward is
divided by its metadata ``cost`` relative to the cheapest configured backend.
All randomness comes from :class:`CounterRng`, whose seed and draw counter are
part of the snapshot, so a restored scheduler makes the same next selection.

:class:`LaneTelemetry` keeps per-lane throughput, token cost and admission /
breakthrough counters for every strategy. It is reporting state only and never
feeds selection.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import math

BANDIT_POLICY_STATE_SCHEMA = "libreevolve.ensemble_bandit_policy_state.v1"
LANE_TELEMETRY_SCHEMA = "libreevolve.ensemble_lane_telemetry.v1"
COUNTER_RNG_POLICY = "sha256_counter_uniform_v1"
COST_NORMALIZATION_POLICY = "metadata_cost_relative_to_cheapest_backend_v1"
THOMPSON_NORMAL_POLICY = "irwin_hall_12_uniform_normal_v1"

LEGACY_STRATEGIES = frozenset({"ucb1", "throughput_depth"})
POLICY_STRATEGIES = frozenset({"sliding_ucb", "thompson", "lane_schedule"})
ENSEMBLE_STRATEGIES = LEGACY_STRATEGIES | POLICY_STRATEGIES

FAST_LANE = "fast_breadth"
STRONG_LANE = "strong_depth"
UNCLASSIFIED_LANE = "unclassified"
LANES = (FAST_LANE, STRONG_LANE, UNCLASSIFIED_LANE)
DEFAULT_LANE_QUOTAS: Mapping[str, float] = {FAST_LANE: 0.8, STRONG_LANE: 0.2}
DEFAULT_SLIDING_WINDOW = 32
MAX_SLIDING_WINDOW = 100_000
DEFAULT_BREAKTHROUGH_REWARD_THRESHOLD = 1.0
MAX_PENDING_DISCOUNTED_REWARDS = 1024
GLOBAL_OWNER = "global"
THOMPSON_REWARD_STD = 0.5

_RNG_DOMAIN = "libreevolve.ensemble_bandit_rng.v1"
_MIN_COST = 1e-6
_FAST_LANE_NAMES = frozenset({"fast", "breadth", "fast_breadth", "flash"})
_STRONG_LANE_NAMES = frozenset({"strong", "depth", "strong_depth", "pro"})
_TELEMETRY_INT_FIELDS = (
    "selections",
    "calls",
    "successes",
    "failures",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_microusd",
    "rewarded_calls",
    "admissions",
    "breakthroughs",
)
_TELEMETRY_FLOAT_FIELDS = ("wall_clock_seconds", "reward_sum")


def classify_lane(metadata: Mapping[str, object]) -> str:
    """Map backend metadata ``model_lane`` (else ``role``) to a lane name."""
    raw = metadata.get("model_lane", metadata.get("role"))
    if not isinstance(raw, str):
        return UNCLASSIFIED_LANE
    normalized = raw.lower().replace("-", "_").replace(" ", "_")
    if normalized in _FAST_LANE_NAMES:
        return FAST_LANE
    if normalized in _STRONG_LANE_NAMES:
        return STRONG_LANE
    return UNCLASSIFIED_LANE


def relative_cost_weights(metadata: Sequence[Mapping[str, object]]) -> list[float]:
    """Return each backend's metadata cost divided by the cheapest backend's.

    ``cost`` is preferred, then ``cost_usd_per_million_tokens``; a backend with
    neither costs 1.0. Weights are relative to every configured backend, not
    the currently eligible ones, so a backend's normalization never changes
    when another backend is quarantined.
    """
    raw: list[float] = []
    for item in metadata:
        value = item.get("cost", item.get("cost_usd_per_million_tokens", 1.0))
        cost = (
            float(value)
            if isinstance(value, (int, float)) and not isinstance(value, bool)
            else 1.0
        )
        if not math.isfinite(cost):
            cost = 1.0
        raw.append(max(cost, _MIN_COST))
    cheapest = min(raw) if raw else 1.0
    return [cost / cheapest for cost in raw]


class CounterRng:
    """Seeded, snapshot-able uniform stream: ``(seed, draws)`` is the whole state."""

    def __init__(self, seed: int, draws: int = 0) -> None:
        self.seed = _require_nonnegative_int(seed, "bandit rng seed")
        self.draws = _require_nonnegative_int(draws, "bandit rng draws")

    def uniform(self) -> float:
        """Return a float in [0, 1) with 53 random bits."""
        digest = hashlib.sha256(
            f"{_RNG_DOMAIN}:{self.seed}:{self.draws}".encode("ascii")
        ).digest()
        self.draws += 1
        return (int.from_bytes(digest[:8], "big") >> 11) / float(1 << 53)

    def standard_normal(self) -> float:
        """Approximate N(0, 1) by the Irwin-Hall sum of twelve uniforms."""
        total = 0.0
        for _ in range(12):
            total += self.uniform()
        return total - 6.0

    def snapshot(self) -> dict:
        return {"policy": COUNTER_RNG_POLICY, "seed": self.seed, "draws": self.draws}


def _bounded_observations(rewards: Sequence[float]) -> list[float]:
    checked = []
    for reward in rewards:
        if isinstance(reward, bool) or not isinstance(reward, (int, float)):
            raise ValueError("rewards must be finite numbers in [0, 1]")
        value = float(reward)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("rewards must be finite numbers in [0, 1]")
        checked.append(value)
    return checked


def ucb1_tuned_score(rewards: Sequence[float], total: int) -> float:
    """Score one arm using bounded observations and UCB1-Tuned Eq. 9.

    ``total`` is the total number of observed pulls across all arms. An unseen
    arm scores infinity; observed arms require total >= their observation count.
    """
    values = _bounded_observations(rewards)
    _require_nonnegative_int(total, "total")
    count = len(values)
    if total < count:
        raise ValueError("total must be at least the arm observation count")
    if not count:
        return math.inf
    mean = math.fsum(values) / count
    second_moment = math.fsum(value * value for value in values) / count
    log_total = math.log(total)
    variance_bound = max(0.0, second_moment - mean * mean) + math.sqrt(
        2.0 * log_total / count
    )
    return mean + math.sqrt(log_total / count * min(0.25, variance_bound))


def _selection_inputs(
    observations: Sequence[Sequence[float]], eligible: Sequence[int]
) -> tuple[list[list[float]], list[int]]:
    values = [_bounded_observations(rewards) for rewards in observations]
    candidates = list(eligible)
    if (
        not candidates
        or any(not _is_index(index, len(values)) for index in candidates)
        or len(set(candidates)) != len(candidates)
    ):
        raise ValueError("eligible must contain distinct valid indices")
    return values, sorted(candidates)


def ucb1_tuned_select(
    observations: Sequence[Sequence[float]], eligible: Sequence[int]
) -> int:
    """Select an eligible arm; unseen arms and exact ties favor the lowest index.

    The horizon counts observations from all arms, including unavailable arms.
    """
    values, candidates = _selection_inputs(observations, eligible)
    total = sum(len(rewards) for rewards in values)
    return max(candidates, key=lambda index: ucb1_tuned_score(values[index], total))


def epsilon_greedy_select(
    observations: Sequence[Sequence[float]],
    eligible: Sequence[int],
    epsilon: float,
    rng: CounterRng,
) -> int:
    """Choose an eligible arm using a replayable epsilon-greedy draw.

    Exploitation uses the empirical mean, treating an unseen arm as zero, and
    breaks ties by lowest index. Exploration samples uniformly from sorted
    eligible indices. Epsilon zero consumes no draws; epsilon one consumes one.
    Intermediate epsilon consumes one decision draw and, on exploration, one
    index draw. Validation happens before any draw.
    """
    values, candidates = _selection_inputs(observations, eligible)
    if isinstance(epsilon, bool) or not isinstance(epsilon, (int, float)):
        raise ValueError("epsilon must be a finite number in [0, 1]")
    if not math.isfinite(epsilon) or not 0.0 <= epsilon <= 1.0:
        raise ValueError("epsilon must be a finite number in [0, 1]")
    explore = epsilon == 1.0 or (epsilon > 0.0 and rng.uniform() < epsilon)
    if explore:
        return candidates[int(rng.uniform() * len(candidates))]
    return max(
        candidates,
        key=lambda index: (
            math.fsum(values[index]) / len(values[index]) if values[index] else 0.0
        ),
    )


class LaneTelemetry:
    """Per-lane throughput, token cost and admission counters (reporting only)."""

    def __init__(
        self,
        backend_metadata: Sequence[Mapping[str, object]],
        *,
        breakthrough_reward_threshold: float = DEFAULT_BREAKTHROUGH_REWARD_THRESHOLD,
    ) -> None:
        self.backend_lanes = [classify_lane(item) for item in backend_metadata]
        self.breakthrough_reward_threshold = _validate_breakthrough_threshold(
            breakthrough_reward_threshold
        )
        self.lanes: dict[str, dict[str, int | float]] = {
            lane: _empty_lane_counters() for lane in LANES
        }

    def observe_selection(self, backend_idx: int) -> None:
        self.lanes[self.backend_lanes[backend_idx]]["selections"] += 1

    def observe_call_record(self, record: Mapping[str, object]) -> None:
        backend_idx = record.get("backend_idx")
        if not _is_index(backend_idx, len(self.backend_lanes)):
            return
        counters = self.lanes[self.backend_lanes[backend_idx]]
        counters["calls"] += 1
        if record.get("status") == "ok":
            counters["successes"] += 1
        else:
            counters["failures"] += 1
        usage = record.get("usage")
        if isinstance(usage, Mapping):
            for field in ("input_tokens", "output_tokens", "total_tokens"):
                value = usage.get(field)
                if _is_positive_int(value):
                    counters[field] += value
        cost_estimate = record.get("cost_estimate")
        if isinstance(cost_estimate, Mapping):
            cost = cost_estimate.get("cost_microusd")
            if _is_positive_int(cost):
                counters["cost_microusd"] += cost
        latency = record.get("latency_sec")
        if isinstance(latency, (int, float)) and not isinstance(latency, bool):
            seconds = float(latency)
            if math.isfinite(seconds) and seconds > 0.0:
                counters["wall_clock_seconds"] += seconds

    def observe_reward(self, backend_idx: int, reward: float) -> None:
        counters = self.lanes[self.backend_lanes[backend_idx]]
        counters["rewarded_calls"] += 1
        counters["reward_sum"] += reward
        if reward > 0.0:
            counters["admissions"] += 1
        if reward >= self.breakthrough_reward_threshold:
            counters["breakthroughs"] += 1

    def counters_snapshot(self) -> dict:
        return {lane: dict(counters) for lane, counters in self.lanes.items()}

    def restore_counters(self, raw: object) -> None:
        self.lanes = _validate_lane_counters(raw)

    def report(self, lane_quotas: Mapping[str, float] | None = None) -> dict:
        """Return counters plus derived per-lane rates."""
        total_selections = sum(int(c["selections"]) for c in self.lanes.values())
        lanes: dict[str, dict] = {}
        for lane in LANES:
            counters = self.lanes[lane]
            successes = int(counters["successes"])
            rewarded = int(counters["rewarded_calls"])
            seconds = float(counters["wall_clock_seconds"])
            lanes[lane] = {
                **counters,
                "backend_indices": [
                    idx for idx, item in enumerate(self.backend_lanes) if item == lane
                ],
                "selection_share": _ratio(int(counters["selections"]), total_selections),
                "target_quota": (
                    None if lane_quotas is None else float(lane_quotas.get(lane, 0.0))
                ),
                "throughput_successes_per_second": (
                    None if seconds <= 0.0 else successes / seconds
                ),
                "success_rate": _ratio(successes, int(counters["calls"])),
                "tokens_per_success": _ratio(int(counters["total_tokens"]), successes),
                "cost_microusd_per_success": _ratio(int(counters["cost_microusd"]), successes),
                "admission_rate": _ratio(int(counters["admissions"]), rewarded),
                "breakthrough_rate": _ratio(int(counters["breakthroughs"]), rewarded),
                "mean_reward": (
                    None if rewarded == 0 else float(counters["reward_sum"]) / rewarded
                ),
            }
        return {
            "schema": LANE_TELEMETRY_SCHEMA,
            "status": "reporting_only_not_selection_input",
            "lane_source": "backend_metadata.model_lane_or_role",
            "admission_definition": "rewarded_call_with_reward_gt_0",
            "breakthrough_definition": "rewarded_call_with_reward_gte_threshold",
            "breakthrough_reward_threshold": self.breakthrough_reward_threshold,
            "throughput_definition": "successful_calls_per_provider_wall_clock_second",
            "lanes": lanes,
        }


class BanditPolicy:
    """Selection state for one of :data:`POLICY_STRATEGIES`.

    Owners separate state the way ``LLMEnsemble`` separates scheduler counts:
    ``"global"`` for shared selection, or a role name under role-scoped
    scheduling.
    """

    def __init__(
        self,
        strategy: str,
        backend_metadata: Sequence[Mapping[str, object]],
        *,
        seed: int,
        sliding_window: int = DEFAULT_SLIDING_WINDOW,
        discount: float | None = None,
        lane_quotas: Mapping[str, float] | None = None,
    ) -> None:
        if strategy not in POLICY_STRATEGIES:
            raise ValueError(f"bandit policy strategy must be one of {sorted(POLICY_STRATEGIES)}")
        self.strategy = strategy
        self.backend_count = len(backend_metadata)
        self.backend_lanes = [classify_lane(item) for item in backend_metadata]
        self.cost_weights = relative_cost_weights(backend_metadata)
        self.sliding_window = validate_sliding_window(sliding_window)
        self.discount = validate_discount(discount)
        self.lane_quotas = validate_lane_quotas(
            DEFAULT_LANE_QUOTAS if lane_quotas is None else lane_quotas
        )
        self.rng = CounterRng(seed)
        self.owners: dict[str, dict] = {}

    # -- configuration -----------------------------------------------------
    def config_record(self) -> dict:
        return {
            "strategy": self.strategy,
            "sliding_window": self.sliding_window,
            "discount": self.discount,
            "lane_quotas": dict(self.lane_quotas),
            "cost_normalization": COST_NORMALIZATION_POLICY,
            "cost_weights": list(self.cost_weights),
            "backend_lanes": list(self.backend_lanes),
            "thompson_normal": THOMPSON_NORMAL_POLICY,
            "thompson_reward_std": THOMPSON_REWARD_STD,
        }

    # -- observation hooks -------------------------------------------------
    def owner_state(self, owner: str) -> dict:
        return self.owners.setdefault(owner, _empty_owner_state(self.backend_count))

    def note_selection(self, owner: str, backend_idx: int) -> None:
        state = self.owner_state(owner)
        state["selections"] += 1
        lane = self.backend_lanes[backend_idx]
        state["lane_selections"][lane] = state["lane_selections"].get(lane, 0) + 1

    def observe_pull(self, owner: str, backend_idx: int, call_id: str | None) -> None:
        """Record a reward-accounted pull; its reward is 0 until rewarded."""
        state = self.owner_state(owner)
        state["pulls"] += 1
        window = state["window"]
        window.append([backend_idx, call_id, 0.0])
        if len(window) > self.sliding_window:
            del window[: len(window) - self.sliding_window]
        if self.discount is not None:
            gamma = self.discount
            state["discounted_counts"] = [gamma * c for c in state["discounted_counts"]]
            state["discounted_wins"] = [gamma * w for w in state["discounted_wins"]]
            state["discounted_counts"][backend_idx] += 1.0
            if call_id is not None:
                pending = state["pending"]
                pending[call_id] = [backend_idx, state["pulls"]]
                while len(pending) > MAX_PENDING_DISCOUNTED_REWARDS:
                    del pending[next(iter(pending))]

    def observe_reward(self, backend_idx: int, call_id: str, reward: float) -> None:
        for state in self.owners.values():
            for entry in reversed(state["window"]):
                if entry[1] == call_id and entry[0] == backend_idx:
                    entry[2] = reward
                    break
            pending = state["pending"]
            if call_id in pending and pending[call_id][0] == backend_idx:
                _, pull_index = pending.pop(call_id)
                age = state["pulls"] - pull_index
                state["discounted_wins"][backend_idx] += reward * _int_pow(
                    self.discount if self.discount is not None else 1.0,
                    age,
                )

    # -- selection ---------------------------------------------------------
    def select(
        self,
        *,
        owner: str,
        eligible: Sequence[int],
        counts: Sequence[int],
        wins: Sequence[float],
        total: int,
        explore_coeff: float,
        tie_break: Callable[[list[int]], int],
    ) -> int:
        candidates = sorted(eligible)
        if not candidates:
            raise ValueError("no eligible LLM backend remains for selection")
        if self.strategy == "sliding_ucb":
            return self._sliding_ucb_select(owner, candidates, explore_coeff, tie_break)
        if self.strategy == "thompson":
            if self.discount is not None:
                state = self.owner_state(owner)
                counts = state["discounted_counts"]
                wins = state["discounted_wins"]
            return self._thompson_select(candidates, counts, wins, explore_coeff, tie_break)
        return self._lane_schedule_select(
            owner, candidates, counts, wins, total, explore_coeff, tie_break
        )

    def _sliding_ucb_select(
        self,
        owner: str,
        candidates: list[int],
        explore_coeff: float,
        tie_break: Callable[[list[int]], int],
    ) -> int:
        state = self.owner_state(owner)
        if self.discount is None:
            n = [0.0] * self.backend_count
            s = [0.0] * self.backend_count
            for idx, _, reward in state["window"]:
                n[idx] += 1.0
                s[idx] += reward
            horizon = float(min(state["pulls"], self.sliding_window))
        else:
            n = list(state["discounted_counts"])
            s = list(state["discounted_wins"])
            horizon = sum(n)
        unseen = [i for i in candidates if n[i] <= 0.0]
        if unseen:
            return tie_break(unseen)
        log_horizon = math.log(max(horizon, 1.0))
        scores = {
            i: (s[i] / n[i]) / self.cost_weights[i]
            + explore_coeff * math.sqrt(log_horizon / n[i])
            for i in candidates
        }
        return _argmax(scores, tie_break)

    def _thompson_select(
        self,
        candidates: list[int],
        counts: Sequence[float],
        wins: Sequence[float],
        explore_coeff: float,
        tie_break: Callable[[list[int]], int],
    ) -> int:
        samples: dict[int, float] = {}
        for i in candidates:
            pulls = max(float(counts[i]), 0.0)
            weight = self.cost_weights[i]
            mean = (float(wins[i]) / pulls if pulls > 0.0 else 0.0) / weight
            spread = explore_coeff * THOMPSON_REWARD_STD / weight / math.sqrt(pulls + 1)
            samples[i] = mean + spread * self.rng.standard_normal()
        return _argmax(samples, tie_break)

    def choose_lane(self, owner: str, candidates: Sequence[int]) -> str | None:
        """Pick the quota lane with the largest deficit among eligible lanes."""
        state = self.owner_state(owner)
        available = {self.backend_lanes[i] for i in candidates}
        quota_lanes = [
            lane for lane in LANES
            if lane in available and self.lane_quotas.get(lane, 0.0) > 0.0
        ]
        if not quota_lanes:
            return None
        quota_total = sum(self.lane_quotas[lane] for lane in quota_lanes)
        planned = sum(state["lane_selections"].get(lane, 0) for lane in quota_lanes) + 1
        deficits = {
            lane: (self.lane_quotas[lane] / quota_total) * planned
            - state["lane_selections"].get(lane, 0)
            for lane in quota_lanes
        }
        best = max(deficits.values())
        return next(lane for lane in quota_lanes if deficits[lane] == best)

    def _lane_schedule_select(
        self,
        owner: str,
        candidates: list[int],
        counts: Sequence[int],
        wins: Sequence[float],
        total: int,
        explore_coeff: float,
        tie_break: Callable[[list[int]], int],
    ) -> int:
        lane = self.choose_lane(owner, candidates)
        pool = (
            candidates
            if lane is None
            else [i for i in candidates if self.backend_lanes[i] == lane]
        )
        unseen = [i for i in pool if counts[i] <= 0]
        if unseen:
            return tie_break(unseen)
        log_total = math.log(max(total, 1))
        scores = {
            i: (float(wins[i]) / counts[i]) / self.cost_weights[i]
            + explore_coeff * math.sqrt(log_total / counts[i])
            for i in pool
        }
        return _argmax(scores, tie_break)

    # -- snapshot ----------------------------------------------------------
    def selection_state(self) -> dict:
        """State that drives selection (used for snapshots and fingerprints)."""
        return {
            "schema": BANDIT_POLICY_STATE_SCHEMA,
            "config": self.config_record(),
            "rng": self.rng.snapshot(),
            "owners": {
                owner: _copy_owner_state(state)
                for owner, state in sorted(self.owners.items())
            },
        }

    def fingerprint_payload(self) -> dict:
        """Selection-driving state without call ids.

        Call ids are bookkeeping for matching late rewards; like the ensemble's
        own fingerprint, this payload leaves them out so a restored scheduler
        and an uninterrupted one fingerprint equally when they select equally.
        """
        state = self.selection_state()
        for owner in state["owners"].values():
            owner["window"] = [[idx, reward] for idx, _, reward in owner["window"]]
            owner["pending"] = list(owner["pending"].values())
        return state

    def restore_selection_state(self, raw: object) -> None:
        config, rng, owners = validate_bandit_policy_state(raw, self.backend_count)
        if config != self.config_record():
            raise ValueError(
                "scheduler bandit_policy_state config does not match the configured policy"
            )
        self.rng = CounterRng(rng["seed"], rng["draws"])
        self.owners = owners


def validate_sliding_window(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > MAX_SLIDING_WINDOW
    ):
        raise ValueError(f"sliding_window must be an integer in [1, {MAX_SLIDING_WINDOW}]")
    return value


def validate_discount(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("bandit discount must be a number in (0, 1) or None")
    numeric = float(value)
    if not math.isfinite(numeric) or not 0.0 < numeric < 1.0:
        raise ValueError("bandit discount must be a number in (0, 1) or None")
    return numeric


def validate_lane_quotas(value: object) -> dict[str, float]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError(f"lane_quotas must be a non-empty mapping over {list(LANES)}")
    quotas: dict[str, float] = {}
    for lane in LANES:
        if lane not in value:
            continue
        quota = value[lane]
        if isinstance(quota, bool) or not isinstance(quota, (int, float)):
            raise ValueError(f"lane_quotas[{lane}] must be a number in [0, 1]")
        numeric = float(quota)
        if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0:
            raise ValueError(f"lane_quotas[{lane}] must be a number in [0, 1]")
        quotas[lane] = numeric
    unknown = sorted(str(key) for key in value if key not in LANES)
    if unknown:
        raise ValueError(f"lane_quotas has unknown lanes: {unknown}")
    if sum(quotas.values()) <= 0.0:
        raise ValueError("lane_quotas must give at least one lane a positive quota")
    return quotas


def validate_bandit_policy_state(
    raw: object,
    backend_count: int,
) -> tuple[dict, dict, dict[str, dict]]:
    """Validate a ``bandit_policy_state`` snapshot; returns (config, rng, owners)."""
    expected = {"schema", "config", "rng", "owners", "lane_telemetry"}
    if not isinstance(raw, dict) or not {"schema", "config", "rng", "owners"} <= set(raw):
        raise ValueError("scheduler bandit_policy_state must contain schema, config, rng and owners")
    if set(raw) - expected:
        raise ValueError(
            f"scheduler bandit_policy_state has unsupported fields: {sorted(set(raw) - expected)}"
        )
    if raw["schema"] != BANDIT_POLICY_STATE_SCHEMA:
        raise ValueError("scheduler bandit_policy_state schema is unsupported")
    config = raw["config"]
    if not isinstance(config, dict) or config.get("strategy") not in POLICY_STRATEGIES:
        raise ValueError("scheduler bandit_policy_state config is invalid")
    rng = raw["rng"]
    if (
        not isinstance(rng, dict)
        or set(rng) != {"policy", "seed", "draws"}
        or rng["policy"] != COUNTER_RNG_POLICY
    ):
        raise ValueError("scheduler bandit_policy_state rng is invalid")
    _require_nonnegative_int(rng["seed"], "scheduler bandit_policy_state rng seed")
    _require_nonnegative_int(rng["draws"], "scheduler bandit_policy_state rng draws")
    owners_raw = raw["owners"]
    if not isinstance(owners_raw, dict):
        raise ValueError("scheduler bandit_policy_state owners must be a mapping")
    owners = {
        owner: _validate_owner_state(owner, state, backend_count)
        for owner, state in owners_raw.items()
    }
    if "lane_telemetry" in raw:
        _validate_lane_counters(raw["lane_telemetry"])
    return dict(config), dict(rng), owners


def _validate_owner_state(owner: object, raw: object, backend_count: int) -> dict:
    fields = {
        "pulls",
        "selections",
        "window",
        "discounted_counts",
        "discounted_wins",
        "pending",
        "lane_selections",
    }
    if not isinstance(owner, str) or not owner:
        raise ValueError("scheduler bandit_policy_state owner must be a non-empty string")
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ValueError(f"scheduler bandit_policy_state owner {owner!r} is invalid")
    pulls = _require_nonnegative_int(raw["pulls"], "bandit owner pulls")
    selections = _require_nonnegative_int(raw["selections"], "bandit owner selections")
    window = raw["window"]
    if not isinstance(window, list) or len(window) > min(pulls, MAX_SLIDING_WINDOW):
        raise ValueError(f"scheduler bandit_policy_state owner {owner!r} window is invalid")
    checked_window = []
    for entry in window:
        if not isinstance(entry, list) or len(entry) != 3:
            raise ValueError("scheduler bandit_policy_state window entry is invalid")
        idx, call_id, reward = entry
        if not _is_index(idx, backend_count):
            raise ValueError("scheduler bandit_policy_state window backend index is invalid")
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            raise ValueError("scheduler bandit_policy_state window call id is invalid")
        checked_window.append([idx, call_id, _require_reward(reward)])
    vectors = {}
    for field in ("discounted_counts", "discounted_wins"):
        vector = raw[field]
        if not isinstance(vector, list) or len(vector) != backend_count:
            raise ValueError(f"scheduler bandit_policy_state {field} is invalid")
        vectors[field] = [_require_reward(value) for value in vector]
    pending_raw = raw["pending"]
    if not isinstance(pending_raw, dict) or len(pending_raw) > MAX_PENDING_DISCOUNTED_REWARDS:
        raise ValueError("scheduler bandit_policy_state pending is invalid")
    pending = {}
    pending_pull_indices = set()
    for call_id, item in pending_raw.items():
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not _is_index(item[0], backend_count)
            or isinstance(item[1], bool)
            or not isinstance(item[1], int)
            or not 1 <= item[1] <= pulls
        ):
            raise ValueError("scheduler bandit_policy_state pending entry is invalid")
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("scheduler bandit_policy_state pending call id is invalid")
        if item[1] in pending_pull_indices:
            raise ValueError("scheduler bandit_policy_state pending pull index is duplicated")
        pending_pull_indices.add(item[1])
        pending[call_id] = [item[0], item[1]]
    # JSON object key ordering is not the order in which pulls were recorded.
    pending = dict(sorted(pending.items(), key=lambda entry: entry[1][1]))
    lanes_raw = raw["lane_selections"]
    if not isinstance(lanes_raw, dict) or set(lanes_raw) - set(LANES):
        raise ValueError("scheduler bandit_policy_state lane_selections is invalid")
    lane_selections = {
        lane: _require_nonnegative_int(lanes_raw[lane], "bandit lane selections")
        for lane in LANES
        if lane in lanes_raw
    }
    if sum(lane_selections.values()) != selections:
        raise ValueError("scheduler bandit_policy_state lane_selections must sum to selections")
    return {
        "pulls": pulls,
        "selections": selections,
        "window": checked_window,
        "discounted_counts": vectors["discounted_counts"],
        "discounted_wins": vectors["discounted_wins"],
        "pending": pending,
        "lane_selections": lane_selections,
    }


def _validate_lane_counters(raw: object) -> dict[str, dict[str, int | float]]:
    if not isinstance(raw, dict) or set(raw) != set(LANES):
        raise ValueError("scheduler lane_telemetry must contain every lane")
    lanes: dict[str, dict[str, int | float]] = {}
    expected = set(_TELEMETRY_INT_FIELDS) | set(_TELEMETRY_FLOAT_FIELDS)
    for lane in LANES:
        counters = raw[lane]
        if not isinstance(counters, dict) or set(counters) != expected:
            raise ValueError(f"scheduler lane_telemetry[{lane}] is invalid")
        checked: dict[str, int | float] = {}
        for field in _TELEMETRY_INT_FIELDS:
            checked[field] = _require_nonnegative_int(counters[field], f"lane {field}")
        for field in _TELEMETRY_FLOAT_FIELDS:
            checked[field] = _require_reward(counters[field])
        lanes[lane] = checked
    return lanes


def _empty_lane_counters() -> dict[str, int | float]:
    counters: dict[str, int | float] = {field: 0 for field in _TELEMETRY_INT_FIELDS}
    counters.update({field: 0.0 for field in _TELEMETRY_FLOAT_FIELDS})
    return counters


def _empty_owner_state(backend_count: int) -> dict:
    return {
        "pulls": 0,
        "selections": 0,
        "window": [],
        "discounted_counts": [0.0] * backend_count,
        "discounted_wins": [0.0] * backend_count,
        "pending": {},
        "lane_selections": {},
    }


def _copy_owner_state(state: dict) -> dict:
    return {
        "pulls": state["pulls"],
        "selections": state["selections"],
        "window": [list(entry) for entry in state["window"]],
        "discounted_counts": list(state["discounted_counts"]),
        "discounted_wins": list(state["discounted_wins"]),
        "pending": {key: list(value) for key, value in state["pending"].items()},
        "lane_selections": {
            lane: state["lane_selections"][lane]
            for lane in LANES
            if lane in state["lane_selections"]
        },
    }


def _argmax(scores: Mapping[int, float], tie_break: Callable[[list[int]], int]) -> int:
    best = max(scores.values())
    return tie_break([i for i in sorted(scores) if scores[i] == best])


def _int_pow(base: float, exponent: int) -> float:
    """``base ** exponent`` by squaring, so the result is plain IEEE products."""
    result = 1.0
    factor = base
    remaining = exponent
    while remaining > 0:
        if remaining & 1:
            result *= factor
        factor *= factor
        remaining >>= 1
    return result


def _ratio(numerator: int, denominator: int) -> float | None:
    return None if denominator <= 0 else numerator / denominator


def _is_index(value: object, count: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value < count
    )


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _require_nonnegative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _require_reward(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("scheduler bandit value must be a finite non-negative number")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError("scheduler bandit value must be a finite non-negative number")
    return numeric


def _validate_breakthrough_threshold(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("breakthrough_reward_threshold must be a positive number")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError("breakthrough_reward_threshold must be a positive number")
    return numeric
