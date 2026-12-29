"""Deterministic CFR+ regret-matching policy seed for Kuhn poker."""

# EVOLVE-BLOCK-START regret_policy

def regret_policy(regrets):
    """Choose actions in proportion to positive cumulative CFR+ regret."""
    positive = [max(0.0, float(regret)) for regret in regrets]
    total = sum(positive)
    if total == 0.0:
        return [0.5, 0.5]
    return [value / total for value in positive]

# EVOLVE-BLOCK-END
