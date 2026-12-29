# Job-shop scheduling (engineering preview)

Each split contains four seeded 6×6 and four seeded 10×10 synthetic job shops.
Each job visits a random permutation of the machines with integer operation
lengths from 1 to 20 ticks. The simulator completes all work ending at a tick
before dispatching in machine order. See `task_description.txt` for the five
inputs and tie breaking.

`mean_spt_ratio` is the mean of `SPT makespan / candidate makespan` over
instances. Higher is better; values above 1 beat the shortest-processing-time
seed on this metric. `mean_fifo_ratio` uses FIFO instead and is diagnostic.
The bounds allow improvements: no baseline takes more than the total work,
and even a perfect schedule needs at least total work divided by the machine
count (at most ten machines). Invalid rules and non-finite priorities invalidate
the entire evaluation.

Use the bundled validator for an explicit post-search check of a frozen rule:

```python
from pathlib import Path
from libreevolve.problems.examples.job_shop_scheduling import validate

code = Path("frozen_rule.py").read_text(encoding="utf-8")
print(validate.evaluate_holdout(code))
```

Search calls only `evaluate(code)`. The separate reporting seeds live under
`held_out/`, which is not copied into scaffolds. Do not use reporting scores
for selection or stopping. Direct calls execute code in the caller; use trusted
code only. Local subprocess evaluation is not a security sandbox. These small
synthetic cases are not production scheduling evidence.
