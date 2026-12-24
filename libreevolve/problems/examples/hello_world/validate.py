"""Deterministic greeting checks for the hello_world quickstart problem.

The engine runs ``evaluate`` in a local subprocess; a direct call executes the
candidate in the caller. Neither path is a hostile-code security sandbox.

A candidate is valid when it defines a callable ``greet`` that returns a
``str`` for every case without raising. ``score`` is the fraction of cases
that match ``"Hello, {name}!"`` exactly, so a valid but wrong seed scores
0.0 and still clears the 0.0 eligibility gate.
"""

CASES = (
    ("World", "Hello, World!"),
    ("Alice", "Hello, Alice!"),
    ("Bob", "Hello, Bob!"),
    ("", "Hello, !"),
    ("Zoë", "Hello, Zoë!"),
)


def evaluate(code: str) -> dict:
    """Score ``code`` against fixed cases; no randomness, I/O or network."""
    namespace: dict = {}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)
    except Exception:
        return _invalid()
    greet = namespace.get("greet")
    if not callable(greet):
        return _invalid()
    passed = 0
    for name, expected in CASES:
        try:
            result = greet(name)
        except Exception:
            return _invalid()
        if type(result) is not str:
            return _invalid()
        if result == expected:
            passed += 1
    return {
        "score": passed / len(CASES),
        "cases_passed": float(passed),
        "is_valid": True,
    }


def _invalid() -> dict:
    return {"score": 0.0, "cases_passed": 0.0, "is_valid": False}
