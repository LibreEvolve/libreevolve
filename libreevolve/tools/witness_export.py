"""Export supplied exact tensor witnesses as standalone verification bundles."""

import hashlib
import json
from fractions import Fraction
from pathlib import Path
import shutil

from libreevolve.problems.benchmarks import tensor_rank_witness
from libreevolve.tools import witness_check


def _json_value(value):
    if isinstance(value, Fraction):
        return str(value) if value.denominator != 1 else value.numerator
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def export_witness(witness, claim, destination):
    """Recheck a witness and claim, then write a fresh portable bundle.

    The claim supplies ``field``, ``expected_shape`` and ``claimed_rank``.
    Existing destinations are never overwritten. No candidate code is executed.
    """
    try:
        # Check the original input before serializing: floats and other invalid
        # values must not be silently converted into acceptable coefficients.
        witness_check.check_bundle({"witness": witness, "claim": claim},
                                   tensor_rank_witness.verify_witness_record)
        record = {"witness": witness, "claim": {key: claim[key] for key in
                  ("field", "expected_shape", "claimed_rank")}}
        payload = (json.dumps(record, default=_json_value, sort_keys=True,
                              ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        # Verify the actual representation that the standalone script will read.
        witness_check.check_bundle(json.loads(payload), tensor_rank_witness.verify_witness_record)
    except (TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise ValueError(f"invalid witness or claim: {exc}") from exc

    verifier = (Path(tensor_rank_witness.__file__).read_bytes() + b"\n\n" +
                Path(witness_check.__file__).read_bytes() +
                b"\n\nif __name__ == '__main__':\n    sys.exit(main(verify_witness_record))\n")
    files = {"verify.py": verifier, "witness.json": payload}
    sums = "".join(f"{hashlib.sha256(content).hexdigest()}  {name}\n"
                   for name, content in sorted(files.items())).encode("ascii")
    destination = Path(destination)
    destination.mkdir()
    try:
        for name, content in files.items():
            (destination / name).write_bytes(content)
        (destination / "SHA256SUMS").write_bytes(sums)
    except BaseException:
        shutil.rmtree(destination)
        raise
    return destination
