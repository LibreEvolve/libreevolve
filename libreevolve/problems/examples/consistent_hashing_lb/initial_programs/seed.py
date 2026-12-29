"""Consistent ring with a soft load limit for indivisible hot keys."""

from hashlib import blake2b


# EVOLVE-BLOCK-START assign_shard
def assign_shard(key_id: int, node_states: list[dict[str, int]], rng_seed: int) -> int:
    """Pick the next clockwise virtual node, skipping busy destinations."""
    # rng_seed is already a stable 64-bit hash of the trace seed and key.
    def distance(node: int, replica: int) -> int:
        label = f"{node}:{replica}".encode("ascii")
        token = int.from_bytes(blake2b(label, digest_size=8).digest(), "big")
        return (token - rng_seed) % (1 << 64)

    ready = [n["id"] for n in node_states if 2 * n["load"] < n["capacity"]]
    if not ready:
        return min(node_states, key=lambda n: n["load"] / n["capacity"])["id"]
    return min((distance(node, i), node) for node in ready for i in range(8))[1]
# EVOLVE-BLOCK-END


def solve(case: dict[str, list[list[int]]]) -> list[int]:
    """Adapt the routing callback to the one-argument CLI witness protocol."""
    capacities = dict(case["nodes"])
    choices = []
    for members in case["memberships"]:
        loads = dict.fromkeys(members, 0)
        for key, weight, seed in case["requests"]:
            snapshot = [{"id": n, "capacity": capacities[n], "load": loads[n]} for n in members]
            choice = assign_shard(key, snapshot, seed)
            if type(choice) is not int or choice not in loads:
                return []
            loads[choice] += weight
            choices.append(choice)
    return choices
