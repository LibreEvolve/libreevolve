"""Public API for exact binary X-component recovery checks.

The implementation lives beside the validator so it is included in copied
problems and in the evaluator's companion-source provenance.
"""

from libreevolve.problems.examples.quantum_syndrome_decoder.quantum_checks import (
    BinaryCode,
    RecoveryResult,
    make_code,
    sample_pauli_errors,
    syndrome,
    verify_recovery,
)

__all__ = [
    "BinaryCode",
    "RecoveryResult",
    "make_code",
    "sample_pauli_errors",
    "syndrome",
    "verify_recovery",
]
