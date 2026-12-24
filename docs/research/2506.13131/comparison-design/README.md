# Fictional comparison design

This inert fixture illustrates one-factor comparisons against a shared baseline.
The three variants separately remove context, remove meta-prompt evolution, or
restrict the evolution scope to the loss function. The same fictional target,
seed and budget are declared in every arm. These fields are design assertions,
not evidence of execution, spending, alignment of real experiments, or artifact
integrity. The validator cannot establish authenticity or scientific parity.

The source describes these distinct ablations in [AlphaEvolve v1 §4](https://arxiv.org/html/2506.13131v1#S4); the fixture's
values and schema are engineering choices, not reported experimental settings.
The source's loss-only comparison concerns tensor decomposition. No prompt,
provider, candidate, evaluator, actual result or scientific replication is
included. The full paired experiment and reviewed real inputs remain open.

Run `python -m libreevolve.tools.comparison_design docs/research/2506.13131/comparison-design/fictional.json`.
