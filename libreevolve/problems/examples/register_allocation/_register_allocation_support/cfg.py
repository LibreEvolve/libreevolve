"""Build weighted interference graphs for small, phi-free synthetic SSA CFGs."""

from dataclasses import dataclass

from .graph import (
    MAX_ACCESSES,
    MAX_RANGES,
    Graph,
    LiveRange,
    Move,
)

MAX_BLOCKS = 128
MAX_INSTRUCTIONS = 4096
MAX_LOOP_DEPTH = 8


@dataclass(frozen=True)
class SSAInstruction:
    """Read operands, then optionally write one result; a copy has one of each."""

    result: str | None = None
    operands: tuple[str, ...] = ()
    is_copy: bool = False


@dataclass(frozen=True)
class SSABlock:
    """A basic block with explicit successor names and fixture-supplied loop depth."""

    name: str
    instructions: tuple[SSAInstruction, ...] = ()
    successors: tuple[str, ...] = ()
    loop_depth: int = 0


def _name(value: object) -> bool:
    return type(value) is str and bool(value)


def _index_cfg(
    blocks: tuple[SSABlock, ...], entry: str,
) -> tuple[dict[str, set[str]], dict[str, tuple[str, int]]]:
    if not isinstance(blocks, tuple) or not 1 <= len(blocks) <= MAX_BLOCKS:
        raise ValueError("invalid block count")
    by_name: dict[str, SSABlock] = {}
    definitions: dict[str, tuple[str, int]] = {}
    instruction_count = access_count = 0
    for block in blocks:
        if not isinstance(block, SSABlock) or not _name(block.name):
            raise ValueError("invalid block")
        if block.name in by_name:
            raise ValueError("duplicate block name")
        by_name[block.name] = block
        if (not isinstance(block.successors, tuple) or len(block.successors) > len(blocks)
                or not all(_name(name) for name in block.successors)
                or len(set(block.successors)) != len(block.successors)):
            raise ValueError("invalid successors")
        if type(block.loop_depth) is not int or not 0 <= block.loop_depth <= MAX_LOOP_DEPTH:
            raise ValueError("invalid loop depth")
        if not isinstance(block.instructions, tuple):
            raise ValueError("invalid instruction collection")
        instruction_count += len(block.instructions)
        if instruction_count > MAX_INSTRUCTIONS:
            raise ValueError("too many instructions")
        for index, op in enumerate(block.instructions):
            if (not isinstance(op, SSAInstruction) or not isinstance(op.operands, tuple)
                    or (op.result is not None and not _name(op.result))):
                raise ValueError("invalid instruction")
            access_count += len(op.operands) + (op.result is not None)
            if access_count > MAX_ACCESSES:
                raise ValueError("too many accesses")
            if not all(_name(operand) for operand in op.operands):
                raise ValueError("invalid operand name")
            if type(op.is_copy) is not bool or (op.is_copy and (op.result is None or len(op.operands) != 1)):
                raise ValueError("invalid copy instruction")
            if op.result is not None:
                if op.result in definitions:
                    raise ValueError("duplicate definition")
                definitions[op.result] = (block.name, index)
                if len(definitions) > MAX_RANGES:
                    raise ValueError("too many live ranges")

    if not _name(entry) or entry not in by_name:
        raise ValueError("unknown entry block")
    predecessors: dict[str, set[str]] = {name: set() for name in by_name}
    for block in blocks:
        for target in block.successors:
            if target not in by_name:
                raise ValueError("unknown successor block")
            predecessors[target].add(block.name)
    reachable = {entry}
    pending = [entry]
    while pending:
        name = pending.pop()
        for target in by_name[name].successors:
            if target not in reachable:
                reachable.add(target)
                pending.append(target)
    if len(reachable) != len(by_name):
        raise ValueError("unreachable blocks")
    return predecessors, definitions


def _dominators(entry: str, predecessors: dict[str, set[str]]) -> dict[str, set[str]]:
    all_names = set(predecessors)
    dominators = {name: {entry} if name == entry else all_names for name in predecessors}
    changed = True
    while changed:
        changed = False
        for name, incoming in predecessors.items():
            if name != entry:
                # All non-entry blocks are reachable, so each has a predecessor.
                updated = {name} | set.intersection(*(dominators[pred] for pred in incoming))
                if updated != dominators[name]:
                    dominators[name] = updated
                    changed = True
    return dominators


def build_interference_graph(blocks: tuple[SSABlock, ...], *, entry: str) -> Graph:
    """Derive exact weighted graph inputs for ``score_assignment``.

    Fixtures provide reachable basic blocks with one static definition per value;
    the definition must dominate every use. Represent live-ins as zero-operand
    definitions in the entry. No phi nodes, instruction constraints or real
    compiler IR are modeled. Each operand occurrence, result and copy costs
    ``10 ** loop_depth`` in its own block (copy weight is the coalescing credit).
    A destination interferes with values live after its write, except for the
    source at a copy, where both names carry the same value. Other edges are
    retained. A fixed point handles branches and backedges.
    """
    predecessors, definitions = _index_cfg(blocks, entry)
    dominators = _dominators(entry, predecessors)
    weights: dict[str, list[int]] = {name: [] for name in definitions}
    moves: list[Move] = []
    generated: dict[str, set[str]] = {}
    exposed: dict[str, set[str]] = {}
    for block in blocks:
        weight = 10 ** block.loop_depth
        defs: set[str] = set()
        uses: set[str] = set()
        for index, op in enumerate(block.instructions):
            for operand in op.operands:
                if operand not in definitions:
                    raise ValueError("undefined operand")
                origin, location = definitions[operand]
                if (origin == block.name and location >= index) or origin not in dominators[block.name]:
                    raise ValueError("definition does not dominate use")
                weights[operand].append(weight)
                if operand not in defs:
                    uses.add(operand)
            if op.result is not None:
                defs.add(op.result)
                weights[op.result].append(weight)
                if op.is_copy:
                    moves.append(Move(op.operands[0], op.result, weight))
        generated[block.name] = defs
        exposed[block.name] = uses

    live_in: dict[str, set[str]] = {name: set() for name in predecessors}

    def live_out(block: SSABlock) -> set[str]:
        return set().union(*(live_in[target] for target in block.successors))

    changed = True
    while changed:
        changed = False
        for block in reversed(blocks):
            name = block.name
            updated = exposed[name] | (live_out(block) - generated[name])
            if updated != live_in[name]:
                live_in[name] = updated
                changed = True

    edges: set[tuple[str, str]] = set()
    for block in blocks:
        live = live_out(block)
        for op in reversed(block.instructions):
            result = op.result
            if result is not None:
                live.discard(result)
                copy_source = op.operands[0] if op.is_copy else None
                for other in live:
                    if other != copy_source:
                        edges.add((result, other) if result < other else (other, result))
            live.update(op.operands)

    return Graph(
        tuple(LiveRange(name, tuple(sorted(weights[name]))) for name in sorted(weights)),
        tuple(sorted(edges)),
        tuple(sorted(moves, key=lambda move: (move.source, move.target))),
    )
