# Fictional result declarations

`python -m libreevolve.tools.result_declarations path/to/declarations.json`
checks a version 1 JSON document containing at least two result declarations.
See `tests/fixtures/result_declarations/valid.json` for the complete shape.
Each declaration has a unique name, an `unobserved` status and a null value.
Task, evaluator, budget amount and unit, metric, and result unit must match
exactly across declarations. Budget amounts must be positive finite numbers.
The validator rejects duplicate JSON keys and unknown or missing fields.
No unit conversion or identity verification is performed.

This is an offline check of fictional declarations, not a measurement, a
benchmark, an experiment, or evidence that two real runs are comparable.
It cannot verify actual resource use, evaluator identity, metric direction,
source fidelity, or scientific reproducibility.
