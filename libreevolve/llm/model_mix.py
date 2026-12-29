"""Offline, matched-budget replay of fixed fast/strong call mixes.

Each seed identifies one fixture position shared by every schedule. Fixtures
contain lane-specific call records, not provider calls. Compute limits are
opaque experiment labels: callers must enforce them when producing fixtures.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
from types import MappingProxyType

from libreevolve.llm.bandit_policies import FAST_LANE, STRONG_LANE, LaneTelemetry

_LANES = (FAST_LANE, STRONG_LANE)
_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cost_microusd")


@dataclass(frozen=True)
class Budget:
    """Ordered fixture seeds and the compute limits used to produce them."""

    seeds: tuple[int, ...]
    compute_limits: Mapping[str, int | float]

    def __post_init__(self) -> None:
        seeds = tuple(self.seeds)
        limits = dict(self.compute_limits)
        if not seeds or any(type(seed) is not int for seed in seeds):
            raise ValueError("budget requires integer fixture seeds")
        if len(set(seeds)) != len(seeds):
            raise ValueError("budget seeds must be unique")
        if not limits or any(
            not isinstance(k, str) or not k or isinstance(v, bool)
            or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0
            for k, v in limits.items()
        ):
            raise ValueError("budget requires positive finite compute limits")
        object.__setattr__(self, "seeds", seeds)
        object.__setattr__(self, "compute_limits", MappingProxyType(limits))


@dataclass(frozen=True)
class Schedule:
    name: str
    budget: Budget
    shares: Mapping[str, float]


def allocate_calls(allowance: int, shares: Mapping[str, float]) -> dict[str, int]:
    """Use largest remainders; ties go to fast. Shares must sum to one."""
    if type(allowance) is not int or allowance <= 0:
        raise ValueError("call allowance must be a positive integer")
    if set(shares) != set(_LANES):
        raise ValueError("shares must specify both lanes")
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or not math.isfinite(v) or v < 0 or v > 1 for v in shares.values()):
        raise ValueError("shares must be finite numbers between zero and one")
    if not math.isclose(sum(shares.values()), 1.0, rel_tol=0, abs_tol=1e-9):
        raise ValueError("shares must sum to one")
    # Normalize decimal representations exactly, so equal remainders stay tied.
    weights = {lane: Fraction(str(shares[lane])) for lane in _LANES}
    total = sum(weights.values())
    exact = {lane: allowance * weights[lane] / total for lane in _LANES}
    result = {lane: math.floor(exact[lane]) for lane in _LANES}
    order = sorted(_LANES, key=lambda lane: -(exact[lane] - result[lane]))
    for lane in order[:allowance - sum(result.values())]:
        result[lane] += 1
    return result


def compare_schedules(
    schedules: Sequence[Schedule],
    fixtures: Mapping[int, Mapping[str, Mapping[str, object]]],
) -> dict[str, dict]:
    """Replay schedules over identical seeds and declared compute limits.

    Reports include both fast and strong lanes, even with a zero quota.
    Each fixture record has status, optional latency_sec, reward, usage and
    cost_estimate in LaneTelemetry's format. Rewards must be in [0, 1].
    Error records may only have zero or missing rewards. Usage totals are
    None unless every call reports that field, including observed zeros.
    """
    if not schedules:
        raise ValueError("at least one schedule is required")
    budget = schedules[0].budget
    names: set[str] = set()
    plans = []
    for schedule in schedules:
        if not schedule.name or schedule.name in names:
            raise ValueError("schedule names must be nonempty and unique")
        names.add(schedule.name)
        if schedule.budget != budget:
            raise ValueError("schedules have incomparable budgets")
        quotas = allocate_calls(len(budget.seeds), schedule.shares)
        # Spread the fixed integer quotas deterministically across fixture seeds.
        assigned = {lane: 0 for lane in _LANES}
        lanes = []
        for step in range(len(budget.seeds)):
            lane = max(_LANES, key=lambda item: (
                (step + 1) * quotas[item] / len(budget.seeds) - assigned[item]
                if assigned[item] < quotas[item] else -math.inf
            ))
            lanes.append(lane)
            assigned[lane] += 1
        plans.append((schedule, quotas, lanes))

    # Validate all required input before recording any observations.
    for _, _, lanes in plans:
        for seed, lane in zip(budget.seeds, lanes):
            if seed not in fixtures:
                raise ValueError(f"missing fixture for seed {seed}")
            if lane not in fixtures[seed]:
                raise ValueError(f"missing lane {lane} for seed {seed}")
            record = fixtures[seed][lane]
            if not isinstance(record, Mapping) or record.get("status") not in ("ok", "error"):
                raise ValueError("fixture status must be ok or error")
            reward = record.get("reward")
            if reward is not None:
                if (isinstance(reward, bool) or not isinstance(reward, (int, float))
                        or not 0 <= reward <= 1):
                    raise ValueError("fixture reward must be a finite number in [0, 1]")
                if record["status"] == "error" and reward > 0:
                    raise ValueError("error fixture cannot have a positive reward")

    results = {}
    for schedule, quotas, lanes in plans:
        telemetry = LaneTelemetry([{"model_lane": lane} for lane in _LANES])
        coverage = {lane: {field: [0, 0] for field in _FIELDS} for lane in _LANES}
        latencies = {lane: [0, 0.0] for lane in _LANES}
        for seed, lane in zip(budget.seeds, lanes):
            record = fixtures[seed][lane]
            latency = record.get("latency_sec")
            if (isinstance(latency, (int, float)) and not isinstance(latency, bool)
                    and math.isfinite(latency) and latency >= 0):
                latencies[lane][0] += 1
                latencies[lane][1] += latency
            idx = _LANES.index(lane)
            telemetry.observe_selection(idx)
            telemetry.observe_call_record({**record, "backend_idx": idx})
            reward = record.get("reward")
            if reward is not None:
                telemetry.observe_reward(idx, float(reward))
            usage = record.get("usage")
            cost = record.get("cost_estimate")
            for field in _FIELDS:
                source = cost if field == "cost_microusd" else usage
                value = source.get(field) if isinstance(source, Mapping) else None
                if type(value) is int and value >= 0:
                    coverage[lane][field][0] += 1
                    coverage[lane][field][1] += value
        report = telemetry.report(schedule.shares)
        report["lanes"] = {lane: report["lanes"][lane] for lane in _LANES}
        for lane, data in report["lanes"].items():
            calls = data["calls"]
            data["target_calls"] = quotas[lane]
            data["coverage"] = {
                field: {"reported": count, "calls": calls,
                        "total": total if calls and count == calls else None,
                        "observed_total": total if count else None}
                for field, (count, total) in coverage[lane].items()
            }
            latency_count, latency_total = latencies[lane]
            data["latency_coverage"] = {
                "reported": latency_count, "calls": calls,
                "total": latency_total if calls and latency_count == calls else None,
                "observed_total": latency_total if latency_count else None,
            }
            if data["latency_coverage"]["total"] is None:
                data["wall_clock_seconds"] = None
                data["throughput_successes_per_second"] = None
            # LaneTelemetry's raw counters treat missing values as zero.
            for field in _FIELDS:
                data[field] = data["coverage"][field]["total"]
            for field, source in (("tokens_per_success", "total_tokens"),
                                  ("cost_microusd_per_success", "cost_microusd")):
                if data[source] is None:
                    data[field] = None
        results[schedule.name] = report
    return results


def _summarize_schedules(reports: Mapping[str, Mapping[str, object]]) -> dict[str, dict]:
    """Aggregate lane observations into comparable per-schedule totals.

    Only lanes with a nonzero target quota participate. Latency and token
    coverage are evaluated independently, and a total is known only when
    every active lane reports it for every assigned call.
    """
    summaries = {}
    for name, report in reports.items():
        lanes = report["lanes"]
        active = [lane for lane in lanes.values() if lane["target_calls"] > 0]
        calls = sum(lane["calls"] for lane in active)
        successes = sum(lane["successes"] for lane in active)
        failures = sum(lane["failures"] for lane in active)
        rewarded_calls = sum(lane["rewarded_calls"] for lane in active)
        reward_sum = sum(lane["reward_sum"] for lane in active)

        latency_complete = all(
            lane["latency_coverage"]["total"] is not None for lane in active
        )
        seconds = (
            sum(lane["latency_coverage"]["total"] for lane in active)
            if latency_complete else None
        )
        token_complete = all(
            lane["coverage"]["total_tokens"]["total"] is not None for lane in active
        )
        total_tokens = (
            sum(lane["coverage"]["total_tokens"]["total"] for lane in active)
            if token_complete else None
        )
        summaries[name] = {
            "calls": calls,
            "successes": successes,
            "failures": failures,
            "rewarded_calls": rewarded_calls,
            "mean_reward": None if rewarded_calls == 0 else reward_sum / rewarded_calls,
            "wall_clock_seconds": seconds,
            "throughput_successes_per_second": (
                None if seconds is None or seconds == 0 else successes / seconds
            ),
            "total_tokens": total_tokens,
        }
    return summaries
