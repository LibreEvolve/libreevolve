# Multi-objective scoring and constraints

`metrics.yaml` can declare hard feasibility constraints apart from the soft
objectives, and an explicit way to turn several objective scores into one
fitness. Both fields are optional. A file that declares neither keeps the
existing behavior: fitness is the primary metric's direction-normalized score.

```yaml
metrics:
  - {name: quality, primary: true, bounds: [0, 1], weight: 3}
  - {name: cost, direction: minimize, bounds: [0, 10]}
  - {name: memory_mb, direction: minimize, bounds: [0, 512], weight: 0}
constraints:
  - {metric: memory_mb, max: 256}
  - {name: quality_floor, metric: quality, min: 0.2}
fitness_aggregation: chebyshev   # or {method: lexicographic, order: [...], resolution: 0.001}
```

## Constraints

Each constraint names a declared `evaluator` metric and a `min`, a `max` or
both. A candidate the evaluator reports as valid but that breaks a bound is
marked invalid with error `constraint_violation` and the fixed fitness `-0.1`.
The evaluator's own verdict is kept as `evaluator_reported_is_valid`, and
`metadata.constraint_checks` records each bound's limit, value, signed margin
(`limit - value` for `max`, `value - limit` for `min`) and violation. Margins
never enter the fitness of any candidate. A candidate the evaluator itself
reports as invalid stays `domain_invalid`.

## Fitness aggregation

Scores are first normalized to `[0, 1]`, where 1 is best for both directions.
Metrics with `weight: 0` take no part in `mean`, `weighted` or `chebyshev`.

| Method | Fitness |
| --- | --- |
| `mean` | Unweighted mean of the scores. |
| `weighted` | `sum(w * s) / sum(w)`. |
| `chebyshev` | `1 - max((w / max(w)) * (1 - s))`, distance to the ideal point. |
| `lexicographic` | Scores floored to `resolution` steps and packed in `order`; earlier metrics always dominate, later ones break ties. |

The lexicographic `order` defaults to the primary metric followed by the
other positively weighted evaluator metrics. `resolution` (default `0.001`)
must divide 1 into whole steps, and the packed key space must stay at or
below `2**52` so distinct keys keep distinct float fitness values.

Every valid evaluation records `metadata.scalarization`: the method, the
fitness, and each participating metric's weight and normalized score (plus
the quantized key for `lexicographic`). `Problem.scoring_policy()` returns the
declared policy. Pareto archives keep using the per-objective
`objective_scores` vector; scalarization does not replace it.
