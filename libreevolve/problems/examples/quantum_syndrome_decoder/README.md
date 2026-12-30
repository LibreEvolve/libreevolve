# Quantum syndrome decoder (engineering preview)

This offline Python problem measures correction of the X component of a
single round of independent Pauli noise. It assumes perfect Z measurements,
not circuit-level simulation, hardware data or full quantum-state fidelity.

The editable seed receives only a syndrome and parity matrix. It sweeps the
checks in reverse order of their first qubit, making one greedy flip per
unsatisfied check. The validator checks `H c = s` over binary arithmetic and
then scores the residual logical parity, not exact physical error recovery.
A malformed or inconsistent result invalidates the entire evaluation.
`logical_accuracy = 1 - logical_error_rate` pools shots with equal weight.
See `quantum_checks.py` for the boundary convention and logical observable.

From the repository root, the following scores the trusted seed. Direct calls
run candidate Python in the caller; neither this nor the normal local evaluator
subprocess is a security sandbox.

```python
from pathlib import Path
from libreevolve.problems.examples.quantum_syndrome_decoder import validate

root = Path(validate.__file__).parent
source = (root / "initial_programs/seed.py").read_text(encoding="utf-8")
print(validate.evaluate(source))
```

Only `evaluate` supplies search fitness. After freezing the candidate, call
`validate.evaluate_holdout(source)` separately to report performance at higher
noise on longer chains and larger patches. The distinct seeds and settings
live in `held_out/`, outside the editable workspace. Do not use this report for
prompting, selection or stopping. The fixtures are public, not secret tests.
