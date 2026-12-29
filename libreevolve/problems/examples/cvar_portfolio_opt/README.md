# Synthetic allocation (engineering preview)

This offline benchmark uses only generated numbers. It makes no claims about
markets or real-world performance and provides no investment advice.

```sh
libreevolve init --problem cvar_portfolio_opt ./allocation-task
```

The bundled seed assigns `1/N` to each of four assets. The validator calls
`allocate_weights(expected_returns, scenarios, prev_weights, turnover_limit)`
once per period, with fresh Python lists and a scalar cap. Starting at equal
weights, each returned list becomes the next period's prior. Weights must be
finite and nonnegative, sum to one within `1e-7` inclusive, and satisfy
`sum(abs(w - prev) for w, prev in zip(weights, prev_weights)) <= 0.5` exactly.
An invalid return in any period discards all credit.

`evaluate(code)` reports `return_minus_cvar`, the mean over four periods of
expected return minus empirical 95% loss CVaR. Each period has 200 synthetic
correlated scenario rows; CVaR averages the ten largest losses (negated row
returns weighted by the allocation). Higher is better. The raw value can be
negative; the engine normalizes it using the declared bounds `[-0.25, 0.01]`.
The objective has no separate variance penalty.

## Separate stress report

After selection, use the **bundled** validator on a frozen, deterministic
candidate. For example, to check the seed offline:

```python
from pathlib import Path
from libreevolve.problems.examples.cvar_portfolio_opt import validate

root = Path(validate.__file__).parent
code = (root / "initial_programs/seed.py").read_text(encoding="utf-8")
print(validate.evaluate(code))
print(validate.evaluate_holdout(code))
```

`evaluate_holdout` replays the same training inputs, freezes all decisions,
then scores them against independently seeded rows with doubled volatility
and a downward shift of 0.005. The expected-return vector is unchanged.
Stress seeds live under `held_out/`, outside scaffolded tasks and candidate
workspaces. They are public repository fixtures, not secrets. Never use the
report for prompts, stopping or selection. Direct calls execute local code
without a timeout; neither direct calls nor the engine subprocess are a
security sandbox.
