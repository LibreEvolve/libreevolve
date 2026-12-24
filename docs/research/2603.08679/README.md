# Bilateral trade: source and evaluation dossier

This is a research reading record, not a LibreEvolve feature or a scientific reproduction. It summarizes public papers in original words; no paper code, figures, or PDF are included. The repository's engineering preview currently targets bounded bin-packing, so this standalone research path does not imply support for this task.

## Sources and rights

- Yang Cai, Vineet Gupta, Zun Li and Aranyak Mehta, [*A New Lower Bound for the Random Offerer Mechanism in Bilateral Trade using AI-Guided Evolutionary Search*, arXiv:2603.08679v1](https://arxiv.org/html/2603.08679v1), 9 March 2026; [abstract and version record](https://arxiv.org/abs/2603.08679v1). The HTML identifies CC BY 4.0. Section references below are to this version.
- Alexander Novikov et al., [*AlphaEvolve: A coding agent for scientific and algorithmic discovery*, arXiv:2506.13131v1](https://arxiv.org/html/2506.13131v1), 16 June 2025; [version record](https://arxiv.org/abs/2506.13131v1). The HTML identifies CC BY-NC-ND 4.0. The comparison below is an original factual summary; consult the source for its terms.

## Objective and assumptions

In [§3](https://arxiv.org/html/2603.08679v1#S3), one buyer's private value and one seller's private cost are independently drawn from distributions known to the mechanism. First-best gains from trade (FB) are the expected positive buyer-value-minus-seller-cost surplus. Random Offerer (RO) chooses the seller-offering and buyer-offering mechanisms with equal probability. Each offerer chooses a price maximizing its own expected profit against the other side's distribution. The objective is to maximize FB/RO over distribution pairs; a single valid pair supplies a lower bound on that supremum, not an upper bound or the exact worst case.

## Search and candidate

[§4.1–4.2](https://arxiv.org/html/2603.08679v1#S4) describes evolving Python code that generates a seller CDF, initially uniform, while fixing the buyer to discrete equal revenue: `P(b >= m) = 1/m` for integers 1 through H, with zero survival at H+1. Candidate fitness is FB/RO on a discrete domain. The reported H is 20,000. Mutations can change functional form as well as parameters; the paper does not specify enough search history here to reconstruct the run.

In [§5.2–5.3](https://arxiv.org/html/2603.08679v1#S5), the reported seller CDF uses `z = (m+1)/(H+1)` and `0.2*z^(0.15+0.05*sin(2*pi*z)) + 0.8*z^4`, for integer m from 0 through H. The displayed generator clamps values to [0,1] and enforces nondecreasing CDF values. Those details matter when turning a CDF into masses; the simple formula alone should not be silently substituted for the displayed generator. [§4.4](https://arxiv.org/html/2603.08679v1#S4.SS4) also reports an incompletely described subsequent buyer-only search reaching approximately 2.08, and simultaneous evolution below 2.07 with slower progress. Alternating the sides further is proposed as future work. Neither attempt is the fully described main instance.

## Evaluation and reported result

[§3.2](https://arxiv.org/html/2603.08679v1#S3.SS2) defines FB and the two price-optimization mechanisms. [§4.3 and Appendix A](https://arxiv.org/html/2603.08679v1#S4.SS3) describe rounding probability masses to multiples of 10^-15 and using integer arithmetic to compute FB and the optimal offers and their GFT. Appendix A contains the authors' evaluation code; it is not redistributed here. A faithful independent check must account for support endpoints, rounding and normalization, integer scaling, and price ties, and establish that the resulting masses form valid distributions. It must compare individual components as well as the final ratio.

The authors report in [§5.1](https://arxiv.org/html/2603.08679v1#S5.SS1) approximately FB 1.2322, seller-offering 0.3312, buyer-offering 0.8565, RO 0.5939 and FB/RO 2.0749. These rounded display values are not sufficient as exact test vectors. The authors claim a lower bound of 2.0749 for the rounded instance; they explicitly leave the exact ratio of the unrounded mixture open (§4.3). These are author-reported findings, not independently verified by this dossier.

## Relationship to AlphaEvolve

The bilateral-trade authors attribute their search to AlphaEvolve (§4). The [AlphaEvolve paper §2](https://arxiv.org/html/2506.13131v1#S2) describes a general loop that samples existing programs and feedback, asks language models for code changes, evaluates candidates and evolves a population. In this application the generated program represents a distribution, and the task-specific evaluator scores its trade efficiency gap. This analogy does not establish that LibreEvolve implements the authors' search, population policy, model configuration, or evaluator.

## Reproducibility gaps and validation plan

The paper provides a candidate generator and evaluator listing, but this record has not executed or independently audited either. The precise search prompts, model versions, seeds, population and sampling configuration, compute budget, and complete candidate history are not specified in the cited task description. Availability of additional author artifacts and their exact versions should be checked before attempting a replay. Reproducing a result requires independently checking the rounded PMFs and optimal-price tie handling, then running an independently reviewed evaluator against small hand-computable cases before the full H=20,000 instance. A match to displayed rounded metrics alone would not reproduce the stochastic discovery process or prove a bound for the unrounded CDF.

No provider, benchmark, paper code, or scientific calculation was run for this record. The links and section locators support source inspection; they are not evidence of numerical correctness.
