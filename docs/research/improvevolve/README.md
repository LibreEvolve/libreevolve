# ImprovEvolve: source dossier

## Identity and boundary

Alexey Kravatskiy, Valentin Khrulkov and Ivan Oseledets, *ImprovEvolve: Ask AlphaEvolve to Improve the Input Solution and Then Improvise*, [arXiv:2602.10233v1](https://arxiv.org/abs/2602.10233v1), submitted 10 February 2026. This record concerns **v1**, not subsequent revisions. The [v1 PDF](https://arxiv.org/pdf/2602.10233v1) acquired for this audit is 10,158,341 bytes, SHA-256 `8123f1b19d9ba6c891e642be28b1bd4395fff549131d2e45b619dfd28ddfe57a`. The arXiv HTML identifies the license as CC BY 4.0; consult the paper and its license for reuse. This dossier uses independently written summaries, not copied code or figures.

Coverage is the paper's proposed interface, evaluation settings, representative results, and reproducibility boundary. Locators refer to the [v1 HTML](https://arxiv.org/html/2602.10233v1). Reported results below are **authors' claims**, not independent verification. No paper experiment, provider call, or scientific reproduction was performed for this dossier.

## Method and provenance

- [Section 1 and Figure 1](https://arxiv.org/html/2602.10233v1#S1) describe evolving a class with `generate_config(seed)`, `improve(x)`, and `perturb(x, sigma)`. The paper contrasts this decomposition with a program that directly produces a solution in its account of AlphaEvolve. A reduction in cognitive burden is the authors' motivation, not a measured property established here.
- [Section 3, Algorithm 1](https://arxiv.org/html/2602.10233v1#S3) chooses the best of K generated and improved starting solutions, then performs R rounds of M perturb/improve steps. The sample schedule decays geometrically from 100 to 0.001 and restarts per round. Algorithm 1 accepts equal fitness as well as improvement (`>=`), although surrounding prose speaks of improvement. Figure 2 illustrates repair of invalid initial and perturbed packings; validity of the refined result matters. The displayed default K=10, M=10 is not every experiment's budget.
- [Section 3, Initialization Strategy and Evolutionary setup](https://arxiv.org/html/2602.10233v1#S3) report five Gemini 3 Pro initial programs, refined in chat, and Gemini 3 Flash Preview for evolution. The authors used GigaEvo with one MAP-Elites island, fitness as a descriptor in 150 bins, and its default insight, lineage and statistics pipeline. This is an outer search over programs; Algorithm 1 is an inner search over solutions. Section 4 reports six elites, two parents and ten offspring, CPU evaluation during evolution, and temperature 1 with provider defaults. It reports approximately 10 hours per hexagon run and 40 hours per autocorrelation run; those figures do not establish an exact cost or complete budget.
- [Section 4.1 and Tables 1–3](https://arxiv.org/html/2602.10233v1#S4.SS1) report training on HEX 11, then validation on other sizes. The authors report improved packings for 11, 12, 15 and 16 using the evolved program; their human-edited `ImprovEvolve+E` variant is separately credited for 14, 17 and 23. Extended GPU validation for sizes 11–24 used K=100, R=100 and 25 geometrically spaced perturbation levels from 1000 to 0.001. These must not be conflated with the evolution budget or the edited variant. Table 2 gives the problem-specific evolution and validation parameters.
- [Section 4.2 and Appendix B](https://arxiv.org/html/2602.10233v1#S4.SS2) report a 0.96258 lower bound for the second autocorrelation inequality using a human-edited program and expert warm start; the paper compares 0.96102 from AlphaEvolve. This is a reported mathematical result, not a verified witness here. The program, starting function, numerical precision and validity checks matter to any reproduction.
- [Section 5 and Table 4](https://arxiv.org/html/2602.10233v1#S5) compare stage and budget variants on HEX 11. For example, the A-only and A+B rows have different K and R; the result is not a controlled equal-compute estimate of the contribution of each stage. Appendices A and B provide prompts and evolved code; Appendix C provides a program-tuning prompt. Figures 5–8 report distributions and functions, while Figure 9 illustrates a trajectory. These are source material, not independent tests.

## Relation to public LibreEvolve

At public base `0c27860f8996b2b6174df955da3290e3e6dda9b8`, `libreevolve/core/loop.py` coordinates the prompt sampler and program database, while `libreevolve/population/` contains archive machinery. Those broad components resemble an outer evolutionary search; this observation does not establish equivalence to GigaEvo or AlphaEvolve. The paper's three-method candidate interface and its specific inner validation protocol are not established by that resemblance. This dossier does not implement them, assert feature parity, or imply the public engineering preview reproduces the paper. The paper itself says the original AlphaEvolve implementation was not released (§1); its comparison is to the paper's account, not a verified comparison of implementations.

## Reproduction boundary and next checks

A future reproduction needs the exact source revision and dependencies, prompts and initial programs, model versions and provider settings, random seeds, archive and execution configuration, timeouts, hardware, per-stage budgets, and the distinction between evolved and human-edited variants. Pin and independently verify the source code and its license before reuse. The paper's use of provider defaults and interactive refinement leaves details to recover; model versions and services can change. Record any deviations rather than silently substituting them.

Plausible offline contract tests could use deterministic toy functions to check best-of-K selection, schedule restart, tie acceptance, invalid-result handling and separation of outer fitness from inner candidate state. Such fixtures would test a future implementation's control flow only. A scientific replay would additionally need the actual benchmark evaluators and witnesses, independent geometry or numerical validation, repeated runs and resource accounting. None is provided or claimed here; whether the reported results can be reproduced remains open.

## Document validation

From the repository root, check the pinned PDF after independently acquiring it and run the local CLI help as an entry-point smoke test where dependencies are installed:

```sh
printf '%s  %s\n' 8123f1b19d9ba6c891e642be28b1bd4395fff549131d2e45b619dfd28ddfe57a /path/to/2602.10233v1.pdf | sha256sum -c -
python3 docs/research/improvevolve/validate.py
python3 -m libreevolve.cli --help
git show --check HEAD
```

The offline validator checks the presence of key source anchors and evidence boundaries, not their truth. The checksum identifies the audited bytes; it does not validate the paper's claims. CLI help checks only that the existing entry point starts, not the dossier or scientific results.
