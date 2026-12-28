from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError

import pytest

from libreevolve.core.hardware_tiers import (
    Capability, HardwareTierRouter, NoCompatibleWorker, WorkRequest, Worker,
)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def fleet(clock):
    return HardwareTierRouter([
        Worker('cpu', {Capability.CPU_ONLY}, slots=2),
        Worker('simd', {Capability.CPU_ONLY, Capability.SIMD_AVX}),
        Worker('gpu', {Capability.CPU_ONLY, Capability.GPU_CUDA}, tags={'a100'}),
        Worker('hdl', {Capability.VERILOG_SIM, Capability.OCI_ROOTLESS}),
    ], clock=clock)


def req(name, *caps, tags=()):
    return WorkRequest(name, set(caps), set(tags))


def test_immutable_and_validation():
    caps = {Capability.GPU_CUDA}
    worker = Worker('g', caps, tags={'a'})
    caps.clear()
    assert worker.capabilities == frozenset({Capability.GPU_CUDA})
    with pytest.raises(FrozenInstanceError):
        worker.slots = 5
    for slots in (0, -1, True, 1.5):
        with pytest.raises((TypeError, ValueError)):
            Worker('w', set(), slots=slots)
    with pytest.raises((TypeError, ValueError)):
        Worker('w', {'gpu_cuda'})
    with pytest.raises(ValueError):
        HardwareTierRouter([worker, worker])


def test_strict_matching_no_refused_side_effects():
    router = fleet(Clock())
    for work in [req('gpu', Capability.GPU_CUDA, tags={'missing'}),
                 req('hdl', Capability.GPU_CUDA, Capability.VERILOG_SIM),
                 req('oci', Capability.GPU_CUDA, Capability.OCI_ROOTLESS)]:
        before = router.report()
        with pytest.raises(NoCompatibleWorker):
            router.submit(work)
        assert router.report() == before
    for work, worker in [
        (req('c', Capability.CPU_ONLY), 'cpu'),
        (req('s', Capability.SIMD_AVX), 'simd'),
        (req('g', Capability.GPU_CUDA, tags={'a100'}), 'gpu'),
        (req('v', Capability.VERILOG_SIM, Capability.OCI_ROOTLESS), 'hdl'),
    ]:
        router.submit(work)
        assert router.status(work.id).worker_id == worker


def test_capacity_fairness_cancel_and_latency():
    clock = Clock()
    router = HardwareTierRouter([Worker('gpu', {Capability.GPU_CUDA})], clock=clock)
    router.submit(req('one', Capability.GPU_CUDA))
    clock.now = 2
    router.submit(req('two', Capability.GPU_CUDA))
    router.submit(req('three', Capability.GPU_CUDA))
    assert router.status('two').state == 'queued'
    clock.now = 7
    assert router.complete('one')
    assert router.status('two').state == 'running'
    assert router.status('two').dispatch_latency_sec == 5
    assert not router.complete('one')
    assert router.cancel('two')
    assert router.status('three').state == 'running'
    assert not router.cancel('two')
    assert router.cancel('three')
    assert not router.complete('three')
    report = router.report()
    assert report['schema'] == 'libreevolve.hardware_tier_routing.v1'
    assert report['workers'][0]['occupied'] == 0
    assert [w['id'] for w in report['work']] == ['one', 'two', 'three']


def test_queued_cancel_and_head_of_line():
    router = fleet(Clock())
    router.submit(req('g1', Capability.GPU_CUDA))
    router.submit(req('g2', Capability.GPU_CUDA))
    router.submit(req('cpu', Capability.CPU_ONLY))
    assert router.status('cpu').state == 'running'
    assert router.cancel('g2')
    router.complete('g1')
    assert router.status('g2').state == 'cancelled'
    with pytest.raises(KeyError):
        router.cancel('missing')
    with pytest.raises(ValueError):
        router.submit(req('cpu', Capability.CPU_ONLY))


def test_concurrent_submissions_and_release_are_bounded():
    router = HardwareTierRouter([Worker('w', {Capability.CPU_ONLY}, slots=3)])
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda i: router.submit(req(str(i), Capability.CPU_ONLY)), range(60)))
    report = router.report()
    assert report['workers'][0]['occupied'] == 3
    assert sum(w['state'] == 'running' for w in report['work']) == 3
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(router.cancel, [str(i) for i in range(60)] * 2))
    assert router.report()['workers'][0]['occupied'] == 0
    assert all(w['state'] == 'cancelled' for w in router.report()['work'])


def test_fixed_clock_replay():
    def run():
        clock = Clock()
        router = fleet(clock)
        for name in ('a', 'b', 'c'):
            router.submit(req(name, Capability.GPU_CUDA))
        clock.now = 4
        router.complete('a')
        router.cancel('c')
        return router.report()
    assert run() == run()


def test_clock_failure_and_invalid_completion_have_no_effect():
    clock = Clock()
    router = HardwareTierRouter([Worker('w', {Capability.CPU_ONLY})], clock=clock)
    router.submit(req('a', Capability.CPU_ONLY))
    router.submit(req('b', Capability.CPU_ONLY))
    before = router.report()
    with pytest.raises(ValueError):
        router.complete('b')
    clock.now = -1
    with pytest.raises(ValueError):
        router.complete('a')
    assert router.report() == before
    clock.now = 1
    router.complete('a')
    assert router.status('b').dispatch_latency_sec == 1


def test_oldest_compatible_and_worker_ties():
    clock = Clock()
    router = HardwareTierRouter([
        Worker('z', {Capability.GPU_CUDA}), Worker('a', {Capability.GPU_CUDA})
    ], clock=clock)
    router.submit(req('first', Capability.GPU_CUDA))
    assert router.status('first').worker_id == 'a'
    router.submit(req('second', Capability.GPU_CUDA))
    router.submit(req('old', Capability.GPU_CUDA))
    clock.now = 1
    router.submit(req('new', Capability.GPU_CUDA))
    router.complete('first')
    assert router.status('old').worker_id == 'a'
    assert router.status('new').state == 'queued'


def test_missing_accelerators_are_never_downgraded():
    router = HardwareTierRouter([Worker('cpu', {Capability.CPU_ONLY})])
    before = router.report()
    for capability in (Capability.GPU_CUDA, Capability.VERILOG_SIM, Capability.OCI_ROOTLESS):
        with pytest.raises(NoCompatibleWorker):
            router.submit(req(capability.value, capability))
    assert router.report() == before
