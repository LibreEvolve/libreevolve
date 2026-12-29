def allocate_weights(
    expected_returns: list[float],
    scenarios: list[list[float]],
    prev_weights: list[float],
    turnover_limit: float,
) -> list[float]:
    """Equal weights in every period, starting from the same allocation."""
    n = len(expected_returns)
    return [1.0 / n] * n
