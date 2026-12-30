"""Export supplied exact tensor witnesses as standalone verification bundles."""

import hashlib
import json
from fractions import Fraction
from pathlib import Path
import shutil
from typing import Any, Mapping

from libreevolve.problems.benchmarks.matrix_certification import (
    CertificationError,
    decomposition_from_record,
    verify_certificate_record,
)
from libreevolve.problems.benchmarks.matrix_cascade_fixture import TARGET_ID
from libreevolve.problems.benchmarks.matrix_evolution_fixture import (
    EVOLUTION_SEED_RUN_SCHEMA,
)
from libreevolve.problems.benchmarks import tensor_rank_witness
from libreevolve.tools import witness_check


# Kept in the module so installed distributions can export without a source checkout.
_LICENSE_NOTICE = """# MIT License
#
# Copyright (c) 2026 Timothy Gregg / CompleteTech (complete.tech)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""


def _json_value(value: Any) -> str | int | dict[str, list[int]]:
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return value.numerator
        # The tensor verifier limits rational strings to 64 digits per part.
        if abs(value.numerator) < 10**64 and value.denominator < 10**64:
            return str(value)
        return {"$fraction": [value.numerator, value.denominator]}
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def export_witness(witness: dict[str, Any], claim: dict[str, Any],
                   destination: str | Path) -> Path:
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
        witness_check.check_bundle(witness_check.load_bundle(payload),
                                   tensor_rank_witness.verify_witness_record)
    except (TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise ValueError(f"invalid witness or claim: {exc}") from exc

    verifier = (_LICENSE_NOTICE.encode("utf-8") +
                Path(tensor_rank_witness.__file__).read_bytes() + b"\n\n" +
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


def _export_matrix_fixture_run(run: Mapping[str, Any], destination: str | Path) -> Path:
    """Export one explicitly supplied matrix evolution fixture seed record."""
    if not isinstance(run, Mapping):
        raise ValueError("fixture run must be a mapping")
    if run.get("schema") != EVOLUTION_SEED_RUN_SCHEMA or run.get("fixture") is not True:
        raise ValueError("record is not a marked matrix evolution seed fixture")
    if run.get("target_id") != TARGET_ID:
        raise ValueError("fixture run target does not match the matrix task")

    final = run.get("final")
    if not isinstance(final, Mapping):
        raise ValueError("fixture run requires a final record")
    try:
        decomposition = decomposition_from_record(final.get("decomposition"))
    except (CertificationError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid final decomposition: {exc}") from exc

    rank = final.get("rank")
    if type(rank) is not int or type(decomposition.claimed_rank) is not int:
        raise ValueError("final rank and decomposition claimed_rank must be integers")
    if (decomposition.n, decomposition.m, decomposition.p, decomposition.field) != (2, 2, 2, "Z"):
        raise ValueError("fixture export supports only the integer <2,2,2> task")
    if rank != decomposition.claimed_rank:
        raise ValueError("final rank does not match decomposition claimed_rank")

    certificate = final.get("certificate")
    if not isinstance(certificate, Mapping) or certificate.get("certified") is not True:
        raise ValueError("final certificate must be present and certified")
    if (certificate.get("field") != decomposition.field
            or certificate.get("shape") != [decomposition.n, decomposition.m, decomposition.p]
            or type(certificate.get("claimed_rank")) is not int
            or certificate.get("claimed_rank") != rank):
        raise ValueError("final certificate conflicts with decomposition")
    verdict = verify_certificate_record(
        certificate, final.get("decomposition"), expected_shape=(2, 2, 2)
    )
    if not verdict.certified:
        raise ValueError("final certificate does not certify the decomposition")

    witness = {
        "schema": tensor_rank_witness.WITNESS_SCHEMA,
        "version": tensor_rank_witness.WITNESS_VERSION,
        "field": decomposition.field,
        "n": decomposition.n,
        "m": decomposition.m,
        "p": decomposition.p,
        "rank": rank,
        "u": decomposition.u,
        "v": decomposition.v,
        "w": decomposition.w,
    }
    claim = {
        "field": decomposition.field,
        "expected_shape": [decomposition.n, decomposition.m, decomposition.p],
        "claimed_rank": rank,
    }
    return export_witness(witness, claim, destination)
