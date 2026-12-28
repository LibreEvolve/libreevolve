"""Export supplied exact tensor witnesses as standalone verification bundles."""

import hashlib
import json
from fractions import Fraction
from pathlib import Path
import shutil
import sys
from typing import Any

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


def _json_value(value: Any) -> str | int:
    if isinstance(value, Fraction):
        return str(value) if value.denominator != 1 else value.numerator
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _portable_int(text: str) -> int:
    # The isolated verifier ignores PYTHONINTMAXSTRDIGITS and uses this default.
    if len(text.lstrip("-")) > sys.int_info.default_max_str_digits:
        raise ValueError("integer exceeds the isolated verifier's digit limit")
    return int(text)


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
        witness_check.check_bundle(json.loads(payload, parse_int=_portable_int),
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
