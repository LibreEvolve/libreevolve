# AlphaEvolve comparison: bounded first side

This is a partial comparison for issue 19, not a completed cross-paper review. The local record has no source evidence for 2602.15951: its edition and all six comparison answers remain unknown. Do not infer them from related papers. Equivalence is unproven. Findings below are author-reported, not independent reproduction.

The reference is Novikov et al., AlphaEvolve, arXiv:2506.13131v1. The [source record](../2506.13131/source.md), [methods and results](../2506.13131/methods-results.md), and [SHA-256 manifest](../2506.13131/SHA256SUMS) pin the reference edition and the recorded PDF bytes. The PDF itself is absent, so the pin is not a fresh verification of those bytes. The structured [comparison record](comparison.json) captures the same scope.

## Evaluator assumptions

AlphaEvolve (§2.1): The user supplies a machine-gradeable evaluator returning scalar metrics and an initial program with editable regions; evaluator validity is a premise of search.

Question: Does 2602.15951 rely on the same kind of automated evaluation and validity assumptions?

Evidence needed: A versioned 2602.15951 source with evaluator inputs, scoring, validity checks and task definitions, alongside the corresponding AlphaEvolve task evaluator.

2602.15951: unresolved; no local source evidence.

## Prompt construction

AlphaEvolve (§§2.2–2.3): Prompts can include previously scored programs and task context; a separate process can optionally evolve prompt instructions.

Question: How are prior candidates and task context selected and placed into prompts in each system?

Evidence needed: Versioned prompt templates, context selection rules and examples for both systems, including whether and how instructions evolve.

2602.15951: unresolved; no local source evidence.

## Edit representation

AlphaEvolve (§§2.2–2.3): Generation uses structured edit blocks or full-block output, with the initial program marking editable regions.

Question: What edits can each system represent and how are they applied to the parent?

Evidence needed: Versioned generation format, editable boundaries, edit application and failure rules for both systems.

2602.15951: unresolved; no local source evidence.

## Population updates

AlphaEvolve (§§2.4–2.6): Evaluated candidates and results are stored in a database whose design draws on MAP-Elites and island populations.

Question: How do admission, selection and diversity maintenance compare?

Evidence needed: Versioned population update, parent selection, archive and migration rules, including evaluation-failure handling, for both systems.

2602.15951: unresolved; no local source evidence.

## Parallel evaluation

AlphaEvolve (§§2.4–2.6): Evaluation can be staged or parallel; an asynchronous controller coordinates model sampling and evaluation nodes.

Question: Does 2602.15951 evaluate asynchronously, and how do scheduling and result arrival affect updates?

Evidence needed: Versioned descriptions of scheduling, concurrency, result ordering, resource limits and population updates in both systems.

2602.15951: unresolved; no local source evidence.

## Ablation evidence

AlphaEvolve (§4 and Figure 8): Section 4 and Figure 8 compare variants removing evolution, explicit context, meta-prompt evolution, full-file evolution or the larger model; averages cover selected targets and three independent seeds.

Question: Do the papers isolate comparable components under matched conditions, and what effects do they report?

Evidence needed: Versioned ablation definitions, target-level results, run seeds, uncertainty and matched budget and metric protocols for both papers.

2602.15951: unresolved; no local source evidence.

## Fair comparison

Different model calls, tokens, evaluation costs, wall time, hardware or parallelism change search opportunity; record and align these budgets, including failed evaluations.

Different tasks, evaluator validity, score direction, aggregation or held-out data make reported scores incomparable; match definitions and evaluation protocols.

Different seeds, number of independent runs or unreported variability prevent a reliable paired comparison; report seeds, pairing and dispersion.

A future reviewer must obtain and check the versioned 2602.15951 source and task-level protocols before making cross-paper claims. Neither the source pin nor these checks establish scientific reproduction.
