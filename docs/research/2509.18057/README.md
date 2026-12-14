# Reinforced Generation of Combinatorial Structures: source dossier

## Identity and scope

Ansh Nagda, Prabhakar Raghavan and Abhradeep Thakurta, *Reinforced Generation of Combinatorial Structures: Hardness of Approximation*, [arXiv:2509.18057v7](https://arxiv.org/abs/2509.18057v7), submitted 22 September 2025, revised 9 March 2026, DOI [10.48550/arXiv.2509.18057](https://doi.org/10.48550/arXiv.2509.18057). This dossier refers to the [v7 HTML](https://arxiv.org/html/2509.18057v7), whose record identifies CC BY 4.0; it summarizes the paper in original words and links to it rather than redistributing it. Later revisions may differ. The separate [AlphaEvolve paper](https://arxiv.org/abs/2506.13131v1) provides general system context; the target paper is authoritative for this application.

This is a reading and verification map, not a proof audit, implementation, benchmark, provider run or scientific reproduction. It covers the authors' reported methods and conclusions, not every equation or cited prior proof. Numerical results below are authors' claims, not independent findings.

## Method and claims

- [Introduction](https://arxiv.org/html/2509.18057v7#S1) and [Appendix A](https://arxiv.org/html/2509.18057v7#A1): evolve code that constructs a graph, evaluate the construction and use the feedback and prior candidates to propose mutations. The score is a proxy designed by researchers; a reduction and proof are needed to turn a finite graph into an asymptotic hardness claim. Appendix A describes the propose-test-refine loop and an illustrative seed.
- [Section 2](https://arxiv.org/html/2509.18057v7#S2), Theorems 2.1–2.2 and Table 1: for uniformly sampled 3- and 4-regular graphs, the paper reports improved bounds on efficient certification thresholds for MAX-CUT and maximum independent set. The lower bounds depend on Conjecture 2.1; the analytical upper bounds have a different status. The largest reported construction has 163 vertices. Do not describe the conditional lower bounds as unconditional.
- [Section 3](https://arxiv.org/html/2509.18057v7#S3), Theorem 3.1: search for gadgets encoding 3LIN(k) constraints as MAX-k-CUT instances, with distinct completeness and soundness requirements. The reported NP-hardness factors are 0.9649 for k=3 and 0.987 for k=4. The former improves the cited *gadget-based* bound but not the best cited custom-PCP bound. Multiplicity of gadget edges matters. Appendix C gives descriptions for checking them.
- [Section 3.2](https://arxiv.org/html/2509.18057v7#S3.SS2): exhaustive gadget scoring grows exponentially with variables. The authors report evolving a faster verifier, including branch-and-bound, and inspecting it; they report roughly 10,000-fold improvement on final gadgets. They state the final gadgets were also verified by brute force, so theorem validity does not rest on the faster search verifier. A timing claim needs hardware, baselines and repeat runs before independent comparison.
- [Section 4](https://arxiv.org/html/2509.18057v7#S4) and [Appendix D](https://arxiv.org/html/2509.18057v7#A4): the authors report metric TSP inapproximability at 111/110 via a gadget and a modular completeness/soundness reduction from 3LIN(2). The construction includes forced and special edges; checking the finite gadget is necessary but does not itself establish the full reduction.

## Source inventory

| Location | Contents and verification use |
| --- | --- |
| [§1](https://arxiv.org/html/2509.18057v7#S1), [§2](https://arxiv.org/html/2509.18057v7#S2) | Problem framing, random-graph definitions, conjecture and threshold results. Table 1 compares lower and upper bounds; Figure 1 illustrates a 4-regular graph. Recompute graph properties and witnesses separately from the conditional lifting claim. |
| [§3](https://arxiv.org/html/2509.18057v7#S3), §§3.1–3.3 | Gadget search, verifier acceleration and comparison with other techniques. Figures 2 and 3 show MAX-3-CUT and MAX-4-CUT gadgets. Enumerate assignments and preserve edge weights/multiplicity. |
| [§4](https://arxiv.org/html/2509.18057v7#S4), [§5](https://arxiv.org/html/2509.18057v7#S5), [§6](https://arxiv.org/html/2509.18057v7#S6) | Metric TSP reduction and Figure 4 gadget; discussion and acknowledgments. Check finite gadget constraints and review the reduction separately. |
| [Appendix A](https://arxiv.org/html/2509.18057v7#A1) | AlphaEvolve framework, Figure 5 flow and Figure 6 illustrative initial code listing. The listing is an example, not a complete reproducible run. |
| [Appendix B](https://arxiv.org/html/2509.18057v7#A2) | Proofs of average-case theorems, including graph encodings and upper-bound arguments. Decode inputs and independently validate graph properties before auditing proofs. |
| [Appendix C](https://arxiv.org/html/2509.18057v7#A3) | MAX-k-CUT proofs and gadget descriptions, including edge-list code blocks. Reconstruct the weighted multigraphs and compare an exhaustive verifier with any optimized verifier. |
| [Appendix D](https://arxiv.org/html/2509.18057v7#A4) | TSP proof, gadget descriptions and parity-zero alternative; Figures 7–8 and edge-list code blocks. Recheck edge roles and completeness/soundness by enumeration. |
| [References](https://arxiv.org/html/2509.18057v7#bib) | Prior theorems and systems; their proofs and claims are outside this dossier's audit. |

The v7 HTML contains one numbered table, Figures 1–8, the Figure 6 seed listing and code-formatted graph/edge data in Appendices B–D. Equations and inline fragments are not separately inventoried as listings. This map does not assert that the HTML conversion captures every detail of the PDF.

## Relation to LibreEvolve and open verification work

At repository base `44386fcb`, `libreevolve/core/loop.py` coordinates prompt sampling, candidate evaluation and a program database; `libreevolve/core/evaluator.py` and `libreevolve/core/database.py` provide evaluation and retention interfaces. This resembles the general propose/evaluate/retain pattern in [AlphaEvolve §2](https://arxiv.org/html/2506.13131v1#S2), but the public repository's documented engineering preview is bounded Python bin-packing, not this paper's graph search or Google's implementation. Shared vocabulary does not establish identical sampling, models, scores, verifier, search budget or results. See [quickstart](../../alpha-quickstart.md) and [safety](../../safety.md).

For a future independent investigation: (1) obtain and pin the public v7 source and explicitly define graph encodings and arithmetic; (2) check every published witness and compare optimized scoring against a small exhaustive reference, including invalid and boundary inputs; (3) separately audit the reductions and their assumptions, especially Conjecture 2.1; (4) document seeds, prompts, model versions, compute, stopping rules and all candidate outcomes before comparing search effectiveness. The paper does not by itself establish that all such run inputs are available or that a different system can recreate the discoveries. Availability of exact verifier code, full search histories and comparable budgets remains to be established; none is assumed here.
