from fractions import Fraction


# EVOLVE-BLOCK-START place_item
def place_item(item_size: Fraction, open_bin_loads: tuple[Fraction, ...]) -> int | None:
    """Next Fit: keep filling the last bin until it closes."""
    return len(open_bin_loads) - 1 if open_bin_loads else None
# EVOLVE-BLOCK-END
