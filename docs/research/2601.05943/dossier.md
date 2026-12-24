# Global optimization for combinatorial geometry: source dossier

This is a descriptive review of [version 2](https://arxiv.org/html/2601.05943v2) of the paper; the [source record](source.md) identifies the PDF and its rights. Here NLP means nonlinear programming, not natural language processing. The authors compare mathematical optimization formulations with previously reported solutions for selected AlphaEvolve benchmark problems. This is not an audit of AlphaEvolve internals or an independent solver experiment.

## Source map

| Source location | Subject |
| --- | --- |
| [§1](https://arxiv.org/html/2601.05943v2#S1), PDF pp. 1–3 | Motivation, general nonlinear optimization model, and comparison framing. |
| [§2](https://arxiv.org/html/2601.05943v2#S2), PDF pp. 3–6, equations 2–9, Table 1 and Fig. 1 | Distance-ratio formulations and reported configurations. |
| [§3](https://arxiv.org/html/2601.05943v2#S3), PDF pp. 6–8, equations 10–15, Table 2 and Fig. 2 | Variable-radius circle packing in a square or fixed-perimeter rectangle. |
| [§4](https://arxiv.org/html/2601.05943v2#S4), PDF pp. 8–11, equations 16–27, Table 3 and Fig. 3 | Rotatable regular-hexagon packing model and results. |
| [§5](https://arxiv.org/html/2601.05943v2#S5), PDF p. 12; references pp. 13–15 | Conclusions and cited work. |

## Methods and reported results

The authors describe unmodified FICO Xpress and SCIP applied to nonlinear formulations, with solutions checked using the AlphaEvolve repository's validation code (§1). They explicitly say the paper does not identify which solver found each solution and is not intended as a head-to-head solver comparison. The results are author-reported; neither validation code nor solvers were run for this dossier.

For distance ratios, §2 uses scale invariance to express equivalent normalized models, and reports improvements in Table 1. For circles, §3 maximizes the sum of radii under containment and non-overlap constraints; the rectangular variant permits a variable aspect ratio at fixed perimeter. Table 2 reports improvements for selected square and rectangle instances. For hexagons, §4 minimizes the container side length with rotation and separation constraints; Table 3 reports selected improvements. These descriptions do not reproduce the formulations, tables, figures, code, or candidate solutions.

## Boundaries and open questions

- The source reports its own checks and results. This record does not establish independent numerical reproduction, global optimality of the reported candidates, or product behavior.
- Before any future replay, independently establish the exact solver versions, configurations, budgets, hardware, candidate inputs, validator revision and rights to all necessary materials. The source's aggregate attribution does not establish which solver produced each candidate.
- Any comparison with a generated-code search is limited to the particular problems and baselines described in the paper. It does not establish that the two approaches share a method or that these results generalize to other tasks.
- The source's no-derivatives, noncommercial license is a separate rights constraint on reuse. Do not incorporate the paper, its tables, figures, code, or derived materials without appropriate permission. This dossier makes no claim that a scientific implementation has been recovered or validated.
