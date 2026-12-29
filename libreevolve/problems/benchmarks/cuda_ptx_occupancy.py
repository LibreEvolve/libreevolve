"""Deterministic CPU-only model of launch resources and tile coverage.

The caller supplies all limits, lane strides, and output indices. A warp has
32 lanes, banks are 32 four-byte words, and global transactions are modeled
as aligned 128-byte segments for four-byte lane accesses. Broadcasts share a
bank word. Each warp reserves 32 thread and register slots, including a
partial final warp. Address counts are means across warps in the block,
using only active lanes and restarting lane addresses at zero per warp.

The score is occupancy divided by both (1 + bank conflicts) and global
segment count. It is a dimensionless simulation heuristic, not measured
performance. Register allocation granularity, caches, scheduling and actual
kernel semantics are outside this model. Output coordinates are caller claims;
the CPU reference verifies their exact coverage, not computed values.
"""

from dataclasses import dataclass

SCHEMA = "libreevolve.cuda_ptx_harness_report.v1"
WARP_SIZE = 32
MAX_TILE_ELEMENTS = 65536
MAX_TILE_DIMENSION = 65536


@dataclass(frozen=True)
class HardwareLimits:
    """Explicit per-SM capacities and per-block/per-thread limits."""

    max_block_dimensions: tuple[int, int, int]
    max_shared_bytes_per_block: int
    max_threads_per_block: int
    max_threads_per_sm: int
    max_warps_per_sm: int
    max_blocks_per_sm: int
    shared_bytes_per_sm: int
    registers_per_sm: int
    max_registers_per_thread: int


@dataclass(frozen=True)
class Launch:
    """Launch metadata and claimed two-dimensional tile output coordinates.

    Lane addresses start at zero: shared word = lane * shared_stride_words,
    global byte = lane * global_stride_bytes. All lanes access four bytes.
    """

    block: tuple[int, int, int]
    shared_bytes: int
    registers_per_thread: int
    tile: tuple[int, int]
    outputs: tuple[tuple[int, int], ...]
    shared_stride_words: int = 1
    global_stride_bytes: int = 4


def _integer(value: object, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _dimensions(value: object, count: int) -> bool:
    return (isinstance(value, (tuple, list)) and len(value) == count
            and all(_integer(item, 1) for item in value))


def _warp_counts(launch: Launch, lanes: int) -> tuple[int, int]:
    banks: dict[int, set[int]] = {}
    for lane in range(lanes):
        word = lane * launch.shared_stride_words
        banks.setdefault(word % 32, set()).add(word)
    conflicts = sum(len(words) - 1 for words in banks.values())
    segments = set()
    for lane in range(lanes):
        address = lane * launch.global_stride_bytes
        segments.update((address // 128, (address + 3) // 128))
    return conflicts, len(segments)


def _warp_layout(threads: int) -> tuple[int, int, int, int]:
    """Return full warps, tail lanes, warps, and reserved thread slots."""
    full_warps, tail = divmod(threads, WARP_SIZE)
    warps = full_warps + int(tail > 0)
    return full_warps, tail, warps, warps * WARP_SIZE


def simulate(limits: HardwareLimits, launch: Launch) -> dict:
    """Return a JSON-compatible simulated report; invalid inputs score zero."""
    report = {
        "schema": SCHEMA,
        "simulated": True,
        "is_valid": False,
        "errors": [],
        "resident_blocks": 0,
        "theoretical_warp_occupancy": 0.0,
        "shared_bank_conflicts": None,
        "global_segments": None,
        "score": 0.0,
    }

    def reject(message: str) -> dict:
        report["errors"].append(message)
        return report

    if not isinstance(limits, HardwareLimits) or not isinstance(launch, Launch):
        return reject("expected HardwareLimits and Launch")
    positive_limits = (limits.max_threads_per_block, limits.max_threads_per_sm,
                       limits.max_warps_per_sm, limits.max_blocks_per_sm,
                       limits.registers_per_sm, limits.max_registers_per_thread)
    if (not all(_integer(value, 1) for value in positive_limits)
            or not _dimensions(limits.max_block_dimensions, 3)
            or not _integer(limits.max_shared_bytes_per_block)
            or not _integer(limits.shared_bytes_per_sm)):
        return reject("invalid hardware limits")
    if not _dimensions(launch.block, 3):
        return reject("invalid block dimensions")
    if any(size > limit for size, limit in zip(launch.block, limits.max_block_dimensions)):
        return reject("block exceeds per-axis limit")
    threads = launch.block[0] * launch.block[1] * launch.block[2]
    if threads > min(1024, limits.max_threads_per_block):
        return reject("block exceeds thread limit")
    shared_limit = min(limits.max_shared_bytes_per_block, limits.shared_bytes_per_sm)
    if not _integer(launch.shared_bytes) or launch.shared_bytes > shared_limit:
        return reject("shared memory exceeds limit or is invalid")
    if (not _integer(launch.registers_per_thread, 1)
            or launch.registers_per_thread > limits.max_registers_per_thread):
        return reject("registers per thread exceed limit or are invalid")
    if (not _integer(launch.shared_stride_words)
            or not _integer(launch.global_stride_bytes)):
        return reject("invalid address stride")
    if not _dimensions(launch.tile, 2):
        return reject("invalid tile dimensions")
    rows, cols = launch.tile
    if (rows > MAX_TILE_DIMENSION or cols > MAX_TILE_DIMENSION
            or rows * cols > MAX_TILE_ELEMENTS):
        return reject("tile exceeds simulation bounds")
    if (not isinstance(launch.outputs, (tuple, list))
            or len(launch.outputs) != rows * cols
            or any(not isinstance(pos, (tuple, list)) or len(pos) != 2
                   or not all(_integer(i) for i in pos) for pos in launch.outputs)):
        return reject("invalid tile output coverage")
    reference = {(r, c) for r in range(rows) for c in range(cols)}
    observed = [tuple(pos) for pos in launch.outputs]
    if len(set(observed)) != len(observed) or set(observed) != reference:
        return reject("tile output coverage differs from CPU reference")

    full_warps, tail, warps, slots = _warp_layout(threads)
    register_blocks = limits.registers_per_sm // (slots * launch.registers_per_thread)
    if register_blocks == 0:
        return reject("register demand exceeds SM capacity")
    resident = min(limits.max_blocks_per_sm, limits.max_threads_per_sm // slots,
                   limits.max_warps_per_sm // warps, register_blocks)
    if launch.shared_bytes:
        resident = min(resident, limits.shared_bytes_per_sm // launch.shared_bytes)
    if resident == 0:
        return reject("block exceeds SM resource capacity")

    conflicts, segments = _warp_counts(launch, min(threads, WARP_SIZE))
    if full_warps and tail:
        tail_conflicts, tail_segments = _warp_counts(launch, tail)
        conflicts = (full_warps * conflicts + tail_conflicts) / warps
        segments = (full_warps * segments + tail_segments) / warps
    occupancy = resident * warps / limits.max_warps_per_sm
    report.update(is_valid=True, resident_blocks=resident,
                  theoretical_warp_occupancy=occupancy,
                  shared_bank_conflicts=conflicts, global_segments=segments,
                  score=occupancy / ((1 + conflicts) * segments))
    return report


def _simulate_with_diagnostics(limits: HardwareLimits, launch: Launch) -> dict:
    """Return the v1 report with warp alignment details for valid launches."""
    report = simulate(limits, launch)
    if not report["is_valid"]:
        return report

    active_threads = launch.block[0] * launch.block[1] * launch.block[2]
    _, _, warps, reserved_slots = _warp_layout(active_threads)
    report.update(
        warp_aligned=active_threads % WARP_SIZE == 0,
        active_threads=active_threads,
        warps_per_block=warps,
        reserved_slots=reserved_slots,
        idle_slots=reserved_slots - active_threads,
        active_lane_fraction=active_threads / reserved_slots,
    )
    return report
