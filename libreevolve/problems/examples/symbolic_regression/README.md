# Symbolic regression (engineering preview)

This toy task asks for one short arithmetic expression in `x` that fits nine
public samples. The editable seed is the constant `1.0`. Replace it with an
expression, not a Python script. The validator passes the whole file, including
comments, to the bounded AST scorer. It never imports or executes the seed.
See `task_description.txt` for the data and allowed operations.

With LibreEvolve installed, scaffold a training copy and run offline preflight:

```sh
libreevolve init --problem symbolic_regression my-fit
```

`neg_rmse` is the primary objective. The raw score is zero for an exact fit;
normalization maps errors of 10 or more to the worst score without changing
the reported RMSE. The other objective, `simplicity`, is the reciprocal of
the expression node count. Each variable, literal, unary or binary operation
and function call counts once. Both objectives are maximized. To keep
accuracy–size tradeoffs within an archive cell, opt into
`archive_replacement_policy: pareto_front` in your run configuration.

Use the bundled module for a separate, post-search extrapolation report on a
frozen expression. The training copy omits `held_out/`. For example, from a
Python session with the final expression saved as `frozen.py`:

```python
from pathlib import Path
from libreevolve.problems.examples.symbolic_regression.validate import evaluate_holdout

print(evaluate_holdout(Path("frozen.py").read_text(encoding="utf-8")))
```

Do not use this report for selection or stopping. A good fit on either fixed
grid is not a proof of algebraic equivalence or generalization.
