def choose_passes() -> tuple[str, ...]:
    """Choose a bounded ordering of the supported expression graph passes."""
    # EVOLVE-BLOCK-START
    return (
        "constant_folding",
        "common_subexpression_elimination",
        "dead_code_elimination",
        "invariant_motion",
    )
    # EVOLVE-BLOCK-END
