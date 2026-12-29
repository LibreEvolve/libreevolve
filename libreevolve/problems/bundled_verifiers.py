"""Public scoring helpers shared by bundled examples and their scaffolds."""

from pathlib import Path

_PROBLEMS_ROOT = Path(__file__).resolve().parent
_PUBLIC_HELPERS = {
    "tcs_ramanujan": "ramanujan_verifier.py",
    "tcs_max_k_cut": "gadget_verifier.py",
}


def bundled_public_verifier_source(validator: Path) -> Path | None:
    """Return the helper the installed validator uses, not for arbitrary tasks."""
    validator = validator.resolve()
    name = _PUBLIC_HELPERS.get(validator.parent.name)
    if name is None or validator != (
        _PROBLEMS_ROOT / "examples" / validator.parent.name / "validate.py"
    ):
        return None
    # Match the example validators: a sibling helper takes precedence over
    # the standalone implementation in the benchmark package.
    sibling = validator.with_name(name)
    if sibling.is_file():
        return sibling
    return _PROBLEMS_ROOT / "benchmarks" / "tcs_hardness" / name
