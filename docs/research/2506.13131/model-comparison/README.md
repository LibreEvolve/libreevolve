# Fictional model comparison declarations

[AlphaEvolve v1 §2.3](https://arxiv.org/html/2506.13131v1#S2.SS3) describes an ensemble of fast and strong models. This fixture is an engineering illustration, not the paper's experiment or settings. It independently declares fast-only and strong-only baselines and a combination, each with the same fictional target, budget unit and total budget. The validator rejects missing or mixed roles and unequal budgets. It records uncertainty as unmeasured, not as zero.

Run `python -m libreevolve.tools.model_comparison docs/research/2506.13131/model-comparison/fictional.json`.

These are unverified declarations, not evidence of model calls, actual resources spent, results, uncertainty estimates, statistical comparability, source parity, or benchmark performance. Equal call counts need not imply equal cost, tokens, latency, or other resources. Real comparisons require independently reviewed inputs, suitable matched budget dimensions, measurements and uncertainty; this fixture establishes none of them. This contract is separate from the one-factor toggle design in `../comparison-design`.
