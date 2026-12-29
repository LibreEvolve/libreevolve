def decode_syndrome(syndrome: list[int], parity_matrix: list[list[int]]) -> list[int]:
    """Greedily fix each violated check with one flip toward the left edge."""
    recovery = [0] * len(parity_matrix[0])
    # On these patches the first qubit of each check is distinct. Sweeping
    # backwards means the flipped qubit cannot affect a check already fixed.
    order = sorted(range(len(syndrome)), key=lambda i: parity_matrix[i].index(1), reverse=True)
    for i in order:
        row = parity_matrix[i]
        if sum(a * b for a, b in zip(row, recovery)) % 2 != syndrome[i]:
            recovery[row.index(1)] ^= 1
    return recovery
