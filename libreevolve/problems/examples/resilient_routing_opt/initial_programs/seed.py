from collections import deque


def route(
    links: tuple[tuple[str, str, str, float], ...],
    demands: tuple[tuple[str, str, str, float], ...],
    failed: frozenset[str],
) -> list[tuple[str, tuple[str, ...], float]]:
    """Use the first shortest surviving path for each reachable demand."""
    graph = {}
    for name, u, v, capacity in links:
        if name not in failed:
            graph.setdefault(u, []).append((v, name))
            graph.setdefault(v, []).append((u, name))

    allocations = []
    for demand, source, target, amount in demands:
        queue = deque([(source, ())])
        seen = {source}
        while queue:
            node, path = queue.popleft()
            if node == target:
                allocations.append((demand, path, amount))
                break
            for neighbor, link in graph.get(node, ()):
                if neighbor not in seen:
                    queue.append((neighbor, path + (link,)))
                    seen.add(neighbor)
    return allocations
