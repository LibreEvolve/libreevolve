# EVOLVE-BLOCK-START solve
def solve(graph: dict) -> list[int]:
    """Label a caterpillar by walking its spine and handling leaves at each stop."""
    n = graph["vertices"]
    m = len(graph["edges"])
    neighbors = [set() for _ in range(n)]
    for u, v in graph["edges"]:
        neighbors[u].add(v)
        neighbors[v].add(u)

    spine = {v for v in range(n) if len(neighbors[v]) > 1}
    if not spine:
        return list(range(n))
    spine_neighbors = {v: neighbors[v] & spine for v in spine}
    endpoints = [v for v in spine if len(spine_neighbors[v]) <= 1]
    if m != n - 1 or not endpoints or any(len(adj) > 2 for adj in spine_neighbors.values()):
        return list(range(n))

    labels = [-1] * n
    next_label = [0, m]
    step = [1, -1]

    def assign(vertex: int, side: int) -> None:
        labels[vertex] = next_label[side]
        next_label[side] += step[side]

    vertex = min(endpoints)
    side = 0
    while labels[vertex] == -1:
        assign(vertex, side)
        for leaf in sorted(neighbors[vertex] - spine):
            assign(leaf, 1 - side)
        following = [v for v in spine_neighbors[vertex] if labels[v] == -1]
        if not following:
            break
        vertex = following[0]
        side = 1 - side

    return labels if -1 not in labels else list(range(n))
# EVOLVE-BLOCK-END
