"""A fictional, score-independent gate over recorded evidence indicators."""

FIELDS = frozenset({"specific", "supported", "actionable", "contradictory"})


def decide(indicators):
    """Return accept or discard, rejecting malformed records explicitly."""
    if not isinstance(indicators, dict) or indicators.keys() != FIELDS:
        raise ValueError("expected exactly the four evidence indicators")
    if any(type(value) is not bool for value in indicators.values()):
        raise ValueError("indicators must be booleans")
    return "accept" if (indicators["specific"] and indicators["supported"]
                        and indicators["actionable"]
                        and not indicators["contradictory"]) else "discard"
