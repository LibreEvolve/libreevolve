# Hadamard matrices (engineering preview)

Scaffold with `libreevolve init --problem hadamard_matrix my-hadamard`.
From the parent directory, run the bundled seed offline with LibreEvolve installed:

```python
from pathlib import Path
import yaml
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import load_problem

root = Path("my-hadamard")
problem = load_problem(root)
stages = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))["eval_stages"]
result = CascadeEvaluator(problem, stages=stages).evaluate(problem.initial_programs[0], None)
for stage in result.metadata["configured_stage_results"]:
    print(stage["name"], stage["metrics"])
```

The seed truncates a Sylvester matrix. It solves order 8 exactly and leaves
room to improve the other three public orders. Stage 1 checks 8 and 12;
structurally valid matrices advance to stage 2 (20 and 28), whose mean
quality determines final fitness. Without configured stages, `evaluate(code)`
checks all four orders together. These are training cases, not a holdout.

For each order, the exact integer penalty is the sum of absolute off-diagonal
entries of `H H^T`, counting both triangles. Quality divides this penalty by
its maximum `n²(n-1)` and subtracts the result from one. A valid sign matrix
can earn partial credit without being Hadamard. Only zero penalty certifies
orthogonality; skew-Hadamard also requires `H + H^T = 2I`. Check the per-order
flags, not a rounded quality score. The local evaluator is not a sandbox;
run only trusted candidates.
