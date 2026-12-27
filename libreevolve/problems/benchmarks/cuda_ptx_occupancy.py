"""Deterministic CPU-only model of launch resources and tile coverage.

The caller supplies all limits, lane strides, and output indices. A warp has
32 lanes, banks are 32 four-byte words, and global transactions are modeled
as aligned 128-byte segments for four-byte lane accesses. Broadcasts share a
bank word. Counts describe one full warp, not a compiler or device trace.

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
            or not _integer(limits.shared_bytes_per_sm)):
        return reject("invalid hardware limits")
    if not _dimensions(launch.block, 3):
        return reject("invalid block dimensions")
    threads = launch.block[0] * launch.block[1] * launch.block[2]
    if threads > min(1024, limits.max_threads_per_block):
        return reject("block exceeds thread limit")
    if threads % WARP_SIZE:
        return reject("block must be warp aligned")
    if not _integer(launch.shared_bytes) or launch.shared_bytes > limits.shared_bytes_per_sm:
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

    warps = threads // WARP_SIZE
    register_blocks = limits.registers_per_sm // (threads * launch.registers_per_thread)
    if register_blocks == 0:
        return reject("register demand exceeds SM capacity")
    resident = min(limits.max_blocks_per_sm, limits.max_threads_per_sm // threads,
                   limits.max_warps_per_sm // warps, register_blocks)
    if launch.shared_bytes:
        resident = min(resident, limits.shared_bytes_per_sm // launch.shared_bytes)
    if resident == 0:
        return reject("block exceeds SM resource capacity")

    banks: dict[int, set[int]] = {}
    for lane in range(WARP_SIZE):
        word = lane * launch.shared_stride_words
        banks.setdefault(word % 32, set()).add(word)
    conflicts = sum(len(words) - 1 for words in banks.values())
    segments = set()
    for lane in range(WARP_SIZE):
        address = lane * launch.global_stride_bytes
        segments.update((address // 128, (address + 3) // 128))
    occupancy = resident * warps / limits.max_warps_per_sm
    report.update(is_valid=True, resident_blocks=resident,
                  theoretical_warp_occupancy=occupancy,
                  shared_bank_conflicts=conflicts, global_segments=len(segments),
                  score=occupancy / ((1 + conflicts) * len(segments)))
    return report
