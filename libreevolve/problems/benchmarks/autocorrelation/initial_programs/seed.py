"""Uniform normalized starting point for the exact benchmark."""


def mode() -> str:
    return "C1"


# EVOLVE-BLOCK-START heights
def heights() -> tuple[int, ...]:
    """Return the uniform density on one equal-width interval."""
    return (2,)
# EVOLVE-BLOCK-END
