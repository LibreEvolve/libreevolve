# Synthetic precipitation downscaling (engineering preview)

With LibreEvolve installed, run `libreevolve init --problem geospatial_downscaling ./rain-task`
for a local task and offline preflight. No observations, network or GIS packages
are required. The exercise does not measure real-world weather skill.

Implement `downscale(coarse_grid, fine_elevation) -> list[list[float]]`. Each call
receives fresh lists of 8×8 precipitation means and 32×32 elevations, not the
fine precipitation target. Return a finite 32×32 nested list. Each 4×4 block
must preserve its observed mean to absolute tolerance `1e-8`. The seed performs
bilinear interpolation at cell centers, then offsets each block to restore its
mean. A zero-mean elevation residual can redistribute rain within each block.

The scorer averages per-region spatial RMSE and extreme skill separately.
Extreme skill is `1 - RMSE_candidate / RMSE_repeat` on cells at or above the
true 95th percentile. The reference repeats coarse values, **not** the bilinear
seed. Skill can be negative. If reference error is zero, skill is 1 for zero
candidate error and 0 otherwise. Quality is `1 / (1 + rmse + (1 - extreme_skill))`.
Any invalid region invalidates the whole result.

`evaluate` uses only training regions. After search, report a frozen candidate
separately with the bundled evaluator, never for stopping or selection:

```python
from pathlib import Path
from libreevolve.problems.examples.geospatial_downscaling.validate import evaluate_holdout

code = Path("rain-task/initial_programs/seed.py").read_text(encoding="utf-8")
print(evaluate_holdout(code))
```

The reporting split uses different seeds and terrain regimes. It is public
package data, excluded from the scaffold and prompts. Direct evaluation runs
candidate code in the caller; neither it nor local subprocess evaluation is a
security sandbox.
