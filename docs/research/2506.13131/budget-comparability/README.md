# Fictional multi-metric comparability

This offline example represents cost, time, and quality separately for two fictional arms. It checks whether each pair of declared observations is comparable, not whether budgets are equal or which arm is preferable. `unknown` and `unpriced` carry null values; a measured zero remains a measurement. Units and evidence tiers must match exactly. The validator does not convert units or verify the truth of declarations. It does not make model calls, consume private logs, steer runtime, or establish scientific results.

Run `python -m libreevolve.tools.budget_comparability docs/research/2506.13131/budget-comparability/fictional.json` from the repository root. These synthetic inputs are engineering examples, not experimental evidence or claims about a source implementation.
