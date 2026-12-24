def solve(n: int = 26) -> list[tuple[float, float, float]]:
    """Valid baseline: equal circles in staggered rows with a small gap.

    Every circle has radius 0.08 and neighbours are 1e-6 apart, so the packing
    is strictly valid and leaves plenty of room to improve the sum of radii.
    """
    r = 0.08
    rows = [5, 6, 5, 6, 4]
    spacing = 1e-6
    step = 2.0 * r + spacing
    y = r + (1.0 - (2.0 * r + step * (len(rows) - 1))) / 2.0
    circles = []
    for count in rows:
        x = r + (1.0 - (2.0 * r + step * (count - 1))) / 2.0
        for i in range(count):
            circles.append((x + i * step, y, r))
        y += step
    return circles[:n]
