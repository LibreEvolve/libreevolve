"""Offline regression tests for retained sampler merge telemetry."""

import asyncio
from copy import deepcopy
import threading

import pytest

from libreevolve.core.async_sampler import (
    AsyncLLMSamplerController,
    SamplerRequest,
    validate_async_sampler_report,
)
from tests.core.test_async_sampler import FakeLLM, WAIT, _wait_started


async def _report(limit=10, collect=True):
    gate = threading.Event()
    slow, fast = FakeLLM("slow", gates={"p0": gate}), FakeLLM("fast")
    controller = AsyncLLMSamplerController(
        [slow, fast], queue_capacity=4, telemetry_limit=limit
    )
    await controller.start()
    for index in range(3):
        await controller.submit(SamplerRequest(request_id=f"req-{index}", prompt=f"p{index}"))
    await _wait_started(slow, "p0")

    async def wait_for_fast_completion():
        while controller.snapshot()["completion_order"] != [1]:
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_for_fast_completion(), WAIT)
    gate.set()
    await asyncio.wait_for(controller.aclose(), WAIT)
    if collect:
        outcomes = await controller.collect()
        assert [item.sequence for item in outcomes] == [0, 1, 2]
        assert [item.worker_id[-1] for item in outcomes] == ["0", "1", "0"]
    return controller.snapshot()


@pytest.fixture
def report():
    return asyncio.run(_report())


def _codes(report):
    return {item["code"] for item in validate_async_sampler_report(report)["issues"]}


def test_valid_reversed_completion_short_buffer_and_uncollected(report):
    assert report["completion_order"][0] == 1
    assert not _codes(report)
    short = asyncio.run(_report(limit=2))
    assert short["merge_records_truncated"] is True
    assert [row["merge_order"] for row in short["merge_records"]] == [1, 2]
    assert not _codes(short)
    pending = asyncio.run(_report(limit=2, collect=False))
    assert (pending["merge_count"], pending["uncollected_count"]) == (0, 3)
    assert not _codes(pending)


@pytest.mark.parametrize(
    "mutation", ["swap", "duplicate", "gap", "bool_merge", "bool_submission"]
)
def test_rejects_bad_merge_sequence(report, mutation):
    rows = report["merge_records"]
    if mutation == "swap":
        rows[0], rows[1] = rows[1], rows[0]
    elif mutation == "duplicate":
        rows[1] = deepcopy(rows[0])
    elif mutation == "gap":
        rows[1]["merge_order"] = rows[1]["submission_order"] = 9
    elif mutation == "bool_merge":
        rows[1]["merge_order"] = True
    else:
        rows[1]["submission_order"] = True
    assert "nondeterministic_merge_order" in _codes(report)


@pytest.mark.parametrize(
    "field,value",
    [
        ("merge_count", 2),
        ("merge_count", True),
        ("uncollected_count", 1),
        ("uncollected_count", False),
        ("task_record_limit", 2),
        ("task_record_limit", True),
        ("merge_records_truncated", True),
        ("merge_records_truncated", 0),
    ],
)
def test_rejects_bad_merge_accounting(report, field, value):
    report[field] = value
    assert _codes(report)


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_id", []),
        ("task_id", {}),
        ("submission_order", []),
    ],
)
@pytest.mark.parametrize("section", ["task_records", "merge_records"])
def test_malformed_identifiers_are_structured_issues(report, section, field, value):
    report[section][0][field] = value
    assert _codes(report)


@pytest.mark.parametrize("field", ["request_id", "task_id"])
def test_identity_mismatch_in_retained_intersection(field):
    report = asyncio.run(_report(limit=2))
    shared = {r["submission_order"] for r in report["task_records"]} & {
        r["submission_order"] for r in report["merge_records"]
    }
    assert shared
    row = next(r for r in report["merge_records"] if r["submission_order"] in shared)
    row[field] = "different"
    assert _codes(report)


@pytest.mark.parametrize("mutation", ["swap", "duplicate", "missing", "false_truncation"])
def test_rejects_damaged_truncated_window(mutation):
    report = asyncio.run(_report(limit=2))
    rows = report["merge_records"]
    if mutation == "swap":
        rows.reverse()
    elif mutation == "duplicate":
        rows[1] = deepcopy(rows[0])
    elif mutation == "missing":
        rows.pop(0)
    else:
        report["merge_records_truncated"] = False
    assert _codes(report)
