import asyncio
from dataclasses import FrozenInstanceError
import json
import threading

import numpy as np
import pytest

from libreevolve.core.async_sampler import (
    AsyncLLMSamplerController,
    SamplerRequest,
    validate_async_sampler_report,
)
from libreevolve.core.staleness_policy import (
    ArchiveSnapshot,
    StalenessAction,
    StalenessPolicy,
    decide_staleness,
    offline_staleness_report,
)
from tests.core.test_async_sampler import FakeLLM


def test_sampler_keeps_each_dispatch_snapshot_across_reverse_completions():
    gate = threading.Event()
    records = []

    def finished(record):
        records.append(record)
        if record["request_id"] == "fast":
            gate.set()

    async def scenario():
        workers = [FakeLLM("a", gates={"old": gate}), FakeLLM("b")]
        async with AsyncLLMSamplerController(
            workers, queue_capacity=2, execution_record_sink=finished
        ) as sampler:
            slow = await sampler.submit(SamplerRequest(
                "slow", "old", base_snapshot=ArchiveSnapshot(1, 2**53 + 1)
            ))
            fast = await sampler.submit(SamplerRequest(
                "fast", "new", base_snapshot=ArchiveSnapshot(4, None)
            ))
        return slow, fast, await sampler.collect(), sampler.snapshot()

    slow, fast, outcomes, report = asyncio.run(scenario())
    assert (slow.base_archive_epoch, slow.base_best_fitness) == (1, 2**53 + 1)
    assert (fast.base_archive_epoch, fast.base_best_fitness) == (4, None)
    assert [row["task_id"] for row in records] == [fast.task_id, slow.task_id]
    assert report["validation"]["ok"]
    assert [outcome.status for outcome in outcomes] == ["succeeded", "succeeded"]
    # The sink sees completion order, the report and outcomes use submission order.
    assert report["task_records"] == json.loads(json.dumps(records[::-1], allow_nan=False))
    assert [outcome.execution for outcome in outcomes] == report["task_records"]
    assert [(row["base_archive_epoch"], row["base_best_fitness"]) for row in records] == [
        (4, None), (1, 2**53 + 1),
    ]
    current = ArchiveSnapshot(4, 2**53 + 2)
    decisions = offline_staleness_report(
        [(outcome.request.base_snapshot, current) for outcome in outcomes],
        StalenessPolicy.REBASE_IF_DOMINATED,
    )
    assert [(row["staleness_lag"], row["action"]) for row in decisions["rows"]] == [
        (3, "request_fresh"), (0, "admit"),
    ]


def test_cancelled_dispatch_keeps_snapshot_and_failed_retry_does_not_invent_one():
    async def scenario():
        async with AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=1) as sampler:
            failed, = await sampler.sample_all([SamplerRequest("a", "fail", max_attempts=2)])
            await sampler.submit(SamplerRequest("b", "queued", base_snapshot=ArchiveSnapshot(0, 0)))
            await sampler.aclose(cancel_pending=True)
            cancelled, = await sampler.collect()
        return failed.execution, cancelled.execution, sampler.snapshot()

    failed, cancelled, report = asyncio.run(scenario())
    assert report["validation"]["ok"]
    assert (failed["status"], failed["attempt_count"]) == ("failed", 2)
    assert (failed["base_archive_epoch"], failed["base_best_fitness"]) == (None, None)
    assert cancelled["status"] == "cancelled"
    assert (cancelled["base_archive_epoch"], cancelled["base_best_fitness"]) == (0, 0)


def test_sampler_rejects_invalid_snapshots_but_accepts_legacy_records():
    with pytest.raises(ValueError, match="base_snapshot"):
        SamplerRequest("a", "prompt", base_snapshot={"epoch": 0})

    async def scenario():
        async with AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=1) as sampler:
            await sampler.sample_all([SamplerRequest("a", "prompt")])
        return sampler.snapshot()

    report = asyncio.run(scenario())
    row = report["task_records"][0]
    del row["base_archive_epoch"], row["base_best_fitness"]
    assert validate_async_sampler_report(report)["ok"]
    for fields in [
        {"base_archive_epoch": 1},
        {"base_best_fitness": None},
        {"base_archive_epoch": None, "base_best_fitness": 1},
        {"base_archive_epoch": True, "base_best_fitness": None},
        {"base_archive_epoch": 1, "base_best_fitness": float("inf")},
    ]:
        report["task_records"] = [row | fields]
        assert [i["code"] for i in validate_async_sampler_report(report)["issues"]] == [
            "invalid_base_snapshot"
        ]


def test_snapshot_is_immutable():
    snapshot = ArchiveSnapshot(3, 2.5)
    with pytest.raises(FrozenInstanceError):
        snapshot.epoch = 4


@pytest.mark.parametrize("policy", list(StalenessPolicy))
@pytest.mark.parametrize("best", [None, 1.0])
def test_unchanged_archive_is_admitted(policy, best):
    snapshot = ArchiveSnapshot(3, best)
    decision = decide_staleness(snapshot, snapshot, policy)
    assert decision.lag == 0
    assert decision.dominated is (None if best is None else False)
    assert decision.action is StalenessAction.ADMIT


@pytest.mark.parametrize(
    "base,current,dominated",
    [(1.0, 2.0, True), (2.0, 2.0, False), (2.0, 1.0, False),
     (None, None, None), (None, 1.0, None), (1.0, None, None)],
)
def test_stale_dominance_and_policies(base, current, dominated):
    old, new = ArchiveSnapshot(1, base), ArchiveSnapshot(4, current)
    for policy, expected in [
        (StalenessPolicy.ADMIT_ALWAYS, StalenessAction.ADMIT),
        (StalenessPolicy.DROP_STALE, StalenessAction.DROP),
        (StalenessPolicy.REBASE_IF_DOMINATED,
         StalenessAction.REQUEST_FRESH if dominated else StalenessAction.ADMIT),
    ]:
        result = decide_staleness(old, new, policy)
        assert (result.lag, result.dominated, result.action) == (3, dominated, expected)


@pytest.mark.parametrize(
    "base,current,dominated,action",
    [
        (1.0, np.float64(2.0), True, StalenessAction.REQUEST_FRESH),
        (np.float64(2.0), 1.0, False, StalenessAction.ADMIT),
        (1.0, np.float64(1.0), False, StalenessAction.ADMIT),
        (None, np.float64(2.0), None, StalenessAction.ADMIT),
    ],
)
def test_numpy_fitness_dominance_is_native_bool(base, current, dominated, action):
    result = decide_staleness(
        ArchiveSnapshot(1, base), ArchiveSnapshot(2, current),
        StalenessPolicy.REBASE_IF_DOMINATED,
    )
    assert result.dominated is dominated
    assert result.action is action


@pytest.mark.parametrize("float_type", [float, np.float64])
@pytest.mark.parametrize(
    "base,current,dominated",
    [
        (2**53, 2**53 + 1, True),
        (2**53 + 1, 2**53, False),
        (-(2**53 + 1), -(2**53), True),
        (-(2**53), -(2**53 + 1), False),
        (2**53, 2**53, False),
    ],
)
def test_mixed_integer_float_dominance_preserves_integer_precision(
    float_type, base, current, dominated
):
    # Convert only the exactly representable operand, leaving the other an int.
    if abs(base) == 2**53:
        base = float_type(base)
    else:
        current = float_type(current)
    result = decide_staleness(
        ArchiveSnapshot(1, base), ArchiveSnapshot(2, current),
        StalenessPolicy.REBASE_IF_DOMINATED,
    )
    assert result.dominated is dominated
    assert result.action is (
        StalenessAction.REQUEST_FRESH if dominated else StalenessAction.ADMIT
    )


def test_reverse_completions_are_deterministic_and_countable():
    base = ArchiveSnapshot(0, 1.0)
    # Synthetic current snapshots after other completions; decisions do not
    # themselves mutate the archive or dispatch the requested fresh proposals.
    completions = [ArchiveSnapshot(3, 3.0), ArchiveSnapshot(2, 1.0),
                   ArchiveSnapshot(1, 2.0), base]
    for policy, actions in [
        (StalenessPolicy.ADMIT_ALWAYS, [StalenessAction.ADMIT] * 4),
        (StalenessPolicy.DROP_STALE, [StalenessAction.DROP] * 3 + [StalenessAction.ADMIT]),
        (StalenessPolicy.REBASE_IF_DOMINATED,
         [StalenessAction.REQUEST_FRESH, StalenessAction.ADMIT,
          StalenessAction.REQUEST_FRESH, StalenessAction.ADMIT]),
    ]:
        decisions = [decide_staleness(base, current, policy) for current in completions]
        assert [d.action for d in decisions] == actions
        assert [d.lag for d in decisions] == [3, 2, 1, 0]
        assert sum(d.action is StalenessAction.REQUEST_FRESH for d in decisions) == actions.count(StalenessAction.REQUEST_FRESH)
        assert sum(d.action is StalenessAction.DROP for d in decisions) == actions.count(StalenessAction.DROP)
        assert decisions == [decide_staleness(base, current, policy) for current in completions]
    assert base == ArchiveSnapshot(0, 1.0)


def test_offline_report_uses_each_dispatch_completion_pair():
    pairs = [
        (ArchiveSnapshot(2, 1.0), ArchiveSnapshot(3, 2.0)),
        (ArchiveSnapshot(0, 2.0), ArchiveSnapshot(3, 2.0)),
        (ArchiveSnapshot(3, None), ArchiveSnapshot(3, 2.0)),
    ]
    expected_rows = [
        {
            "base_archive_epoch": 2,
            "base_best_fitness": 1.0,
            "completion_epoch": 3,
            "staleness_lag": 1,
            "dominated": True,
            "action": "request_fresh",
        },
        {
            "base_archive_epoch": 0,
            "base_best_fitness": 2.0,
            "completion_epoch": 3,
            "staleness_lag": 3,
            "dominated": False,
            "action": "admit",
        },
        {
            "base_archive_epoch": 3,
            "base_best_fitness": None,
            "completion_epoch": 3,
            "staleness_lag": 0,
            "dominated": None,
            "action": "admit",
        },
    ]

    report = offline_staleness_report(pairs, StalenessPolicy.REBASE_IF_DOMINATED)

    assert report == {
        "rows": expected_rows,
        "totals_by_action": {"admit": 2, "drop": 0, "request_fresh": 1},
    }
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert offline_staleness_report(pairs, StalenessPolicy.DROP_STALE)[
        "totals_by_action"
    ] == {"admit": 1, "drop": 2, "request_fresh": 0}
    assert offline_staleness_report(pairs, StalenessPolicy.ADMIT_ALWAYS)[
        "totals_by_action"
    ] == {"admit": 3, "drop": 0, "request_fresh": 0}


def test_offline_report_empty_input_has_zero_totals():
    assert offline_staleness_report([], StalenessPolicy.ADMIT_ALWAYS) == {
        "rows": [],
        "totals_by_action": {"admit": 0, "drop": 0, "request_fresh": 0},
    }


def test_offline_report_rejects_invalid_policy_and_backward_epoch():
    with pytest.raises(ValueError):
        offline_staleness_report([], "unknown")
    with pytest.raises(ValueError):
        offline_staleness_report(
            [(ArchiveSnapshot(2, 1.0), ArchiveSnapshot(1, 2.0))],
            StalenessPolicy.ADMIT_ALWAYS,
        )


@pytest.mark.parametrize("epoch", [-1, True, 1.5, '1', None])
def test_invalid_epochs_rejected(epoch):
    with pytest.raises(ValueError):
        ArchiveSnapshot(epoch, 1.0)


@pytest.mark.parametrize("score", [float('nan'), float('inf'), -float('inf'), True, '1'])
def test_invalid_fitness_rejected(score):
    with pytest.raises(ValueError):
        ArchiveSnapshot(0, score)


def test_backward_epoch_and_unknown_policy_rejected():
    with pytest.raises(ValueError):
        decide_staleness(ArchiveSnapshot(2, 1), ArchiveSnapshot(1, 2), StalenessPolicy.ADMIT_ALWAYS)
    with pytest.raises(ValueError):
        decide_staleness(ArchiveSnapshot(1, 1), ArchiveSnapshot(1, 1), 'unknown')
