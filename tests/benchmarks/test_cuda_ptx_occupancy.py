"""Offline tests of the declared launch and address model."""
from dataclasses import replace
import json

import pytest

from libreevolve.problems.benchmarks.cuda_ptx_occupancy import (
    HardwareLimits, Launch, _simulate_with_diagnostics, simulate,
)


LIMITS = HardwareLimits(max_block_dimensions=(1024, 1024, 64),
                        max_shared_bytes_per_block=49152,
                        max_threads_per_block=1024, max_threads_per_sm=2048,
                        max_warps_per_sm=64, max_blocks_per_sm=16,
                        shared_bytes_per_sm=65536, registers_per_sm=65536,
                        max_registers_per_thread=255)
LAUNCH = Launch(block=(32, 1, 1), shared_bytes=0, registers_per_thread=32,
                tile=(4, 8), outputs=tuple((r, c) for r in range(4) for c in range(8)))


def test_contiguous_and_conflicting_patterns_rank_deterministically():
    good = simulate(LIMITS, LAUNCH)
    bad = simulate(LIMITS, replace(LAUNCH, shared_stride_words=32, global_stride_bytes=128))
    assert good['schema'] == 'libreevolve.cuda_ptx_harness_report.v1'
    assert good['is_valid'] and bad['is_valid']
    assert good['simulated'] is True
    assert good['shared_bank_conflicts'] == 0
    assert bad['shared_bank_conflicts'] == 31
    assert good['global_segments'] == 1 and bad['global_segments'] == 32
    assert good['score'] > bad['score']
    assert json.dumps(good, sort_keys=True) == json.dumps(simulate(LIMITS, LAUNCH), sort_keys=True)


def test_occupancy_and_resource_exhaustion():
    good = simulate(LIMITS, LAUNCH)
    assert good['resident_blocks'] == 16
    assert good['theoretical_warp_occupancy'] == .25
    exhausted = simulate(replace(LIMITS, registers_per_sm=100), LAUNCH)
    assert not exhausted['is_valid'] and exhausted['score'] == 0
    assert 'register' in exhausted['errors'][0]
    lower = simulate(LIMITS, replace(LAUNCH, block=(1024, 1, 1), registers_per_thread=64))
    assert lower['resident_blocks'] == 1 and lower['theoretical_warp_occupancy'] == .5


@pytest.mark.parametrize('launch', [
    replace(LAUNCH, block=(1025, 1, 1)),
    replace(LAUNCH, block=(0, 1, 1)),
    replace(LAUNCH, shared_bytes=65537),
    replace(LAUNCH, registers_per_thread=256),
    replace(LAUNCH, outputs=LAUNCH.outputs[:-1]),
    replace(LAUNCH, outputs=LAUNCH.outputs[:-1] + (LAUNCH.outputs[0],)),
    replace(LAUNCH, outputs=LAUNCH.outputs[:-1] + ((99, 99),)),
    replace(LAUNCH, tile=(0, 8)),
    replace(LAUNCH, global_stride_bytes=-1),
])
def test_invalid_inputs_never_score(launch):
    result = simulate(LIMITS, launch)
    assert not result['is_valid']
    assert result['score'] == 0
    assert result['errors']
    diagnostic = _simulate_with_diagnostics(LIMITS, launch)
    assert diagnostic == result


def test_invalid_hardware_and_boolean_are_rejected():
    for limits, launch in [(replace(LIMITS, max_warps_per_sm=0), LAUNCH),
                           (LIMITS, replace(LAUNCH, block=(True, 1, 1)))]:
        assert not simulate(limits, launch)['is_valid']


def test_broadcast_is_not_a_bank_conflict():
    result = simulate(LIMITS, replace(LAUNCH, shared_stride_words=0, global_stride_bytes=0))
    assert result['is_valid']
    assert result['shared_bank_conflicts'] == 0
    assert result['global_segments'] == 1


def test_resource_limits_and_multidimensional_block():
    launch = replace(LAUNCH, block=(8, 4, 1), shared_bytes=20000)
    report = simulate(LIMITS, launch)
    assert report['resident_blocks'] == 3
    assert report['theoretical_warp_occupancy'] == 3 / 64
    assert not simulate(replace(LIMITS, max_threads_per_sm=16), launch)['is_valid']
    assert not simulate(replace(LIMITS, max_threads_per_block=16), launch)['is_valid']
    assert not simulate(replace(LIMITS, shared_bytes_per_sm=0), launch)['is_valid']


def test_segment_boundary_and_bounded_tiles():
    report = simulate(LIMITS, replace(LAUNCH, global_stride_bytes=5))
    assert report['global_segments'] == 2
    assert not simulate(LIMITS, replace(LAUNCH, tile=(65537, 1)))['is_valid']
    assert not simulate(LIMITS, replace(LAUNCH, tile=(257, 256)))['is_valid']


def test_invalid_output_shape_and_non_integer_coordinates():
    assert not simulate(LIMITS, replace(LAUNCH, outputs=LAUNCH.outputs[:-1] + ((True, 0),)))['is_valid']
    assert not simulate(LIMITS, replace(LAUNCH, outputs=LAUNCH.outputs[:-1] + ((0,),)))['is_valid']


@pytest.mark.parametrize('threads, warps, conflicts, segments', [
    (1, 1, 0, 1),
    (17, 1, 16, 17),
    (33, 2, 15.5, 16.5),
    (64, 2, 31, 32),
    (66, 3, 21, 22),
])
def test_active_lanes_and_warp_occupancy(threads, warps, conflicts, segments):
    launch = replace(LAUNCH, block=(threads, 1, 1), shared_stride_words=32,
                     global_stride_bytes=128)
    report = simulate(LIMITS, launch)
    assert report['is_valid']
    occupancy = 16 * warps / 64
    assert report['theoretical_warp_occupancy'] == occupancy
    assert report['shared_bank_conflicts'] == conflicts
    assert report['global_segments'] == segments
    assert report['score'] == occupancy / ((1 + conflicts) * segments)


@pytest.mark.parametrize('capacity', [
    dict(max_warps_per_sm=3),
    dict(max_threads_per_sm=96),
    dict(registers_per_sm=96 * 32),
])
def test_partial_warp_reserves_full_slots(capacity):
    report = simulate(replace(LIMITS, **capacity), replace(LAUNCH, block=(3, 11, 1)))
    assert report['resident_blocks'] == 1


def test_warp_alignment_diagnostics_preserve_partial_warps():
    partial = _simulate_with_diagnostics(
        LIMITS, replace(LAUNCH, block=(3, 11, 1)))
    assert partial['is_valid']
    assert partial['active_threads'] == 33
    assert partial['warps_per_block'] == 2
    assert partial['reserved_slots'] == 64
    assert partial['idle_slots'] == 31
    assert partial['active_lane_fraction'] == 33 / 64
    assert partial['warp_aligned'] is False
    aligned = _simulate_with_diagnostics(
        LIMITS, replace(LAUNCH, block=(8, 4, 1)))
    assert aligned['is_valid']
    assert aligned['warp_aligned'] is True
    assert aligned['idle_slots'] == 0


def test_diagnostic_launch_thread_ceiling_and_invalid_coverage():
    permissive = replace(
        LIMITS, max_block_dimensions=(2048, 2048, 2048),
        max_threads_per_block=4096)
    at_ceiling = _simulate_with_diagnostics(
        permissive, replace(LAUNCH, block=(32, 32, 1)))
    assert at_ceiling['is_valid']
    assert at_ceiling['active_threads'] == 1024
    above_ceiling = _simulate_with_diagnostics(
        permissive, replace(LAUNCH, block=(41, 25, 1)))
    assert not above_ceiling['is_valid']
    assert above_ceiling['score'] == 0
    assert 'active_threads' not in above_ceiling
    invalid_coverage = _simulate_with_diagnostics(
        LIMITS, replace(LAUNCH, outputs=LAUNCH.outputs[:-1]))
    assert not invalid_coverage['is_valid']
    assert invalid_coverage['score'] == 0
    assert invalid_coverage['errors'] == ['invalid tile output coverage']
    assert 'active_threads' not in invalid_coverage


@pytest.mark.parametrize('axis', range(3))
def test_block_axis_boundaries(axis):
    limits = replace(LIMITS, max_block_dimensions=(256, 128, 64))
    block = [1, 1, 1]
    block[axis] = limits.max_block_dimensions[axis]
    assert simulate(limits, replace(LAUNCH, block=tuple(block)))['score'] > 0
    block[axis] += 1
    report = simulate(limits, replace(LAUNCH, block=tuple(block)))
    assert not report['is_valid'] and report['score'] == 0


def test_shared_memory_per_block_boundary():
    assert simulate(LIMITS, replace(LAUNCH, shared_bytes=49152))['score'] > 0
    report = simulate(LIMITS, replace(LAUNCH, shared_bytes=49153))
    assert not report['is_valid'] and report['score'] == 0
    assert simulate(replace(LIMITS, max_shared_bytes_per_block=0), LAUNCH)['is_valid']


@pytest.mark.parametrize('limit', [
    dict(max_block_dimensions=(1, 2)),
    dict(max_block_dimensions=(1024, 0, 64)),
    dict(max_block_dimensions=(1024, 1024, True)),
    dict(max_shared_bytes_per_block=-1),
    dict(max_shared_bytes_per_block=True),
])
def test_invalid_block_limits(limit):
    report = simulate(replace(LIMITS, **limit), LAUNCH)
    assert report['errors'] == ['invalid hardware limits']
    assert report['score'] == 0
