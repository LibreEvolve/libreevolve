# Fictional diversity and quality evidence record

This independently authored proposal describes a record for a fictional archive
comparison. It is not an experiment, a report of LibreEvolve behavior, or a
reproduction of any research result. No candidates, provider calls, private
inputs, or measured outcomes are represented here.

## Record to complete before making a claim

| Field | Required declaration or evidence |
| --- | --- |
| Comparison | Identify the baseline and proposed selection policies, the population to which the comparison applies, and the claim being evaluated. |
| Diversity dimension | Name a dimension defined independently of the scalar quality score, its allowed categories, and the fixed rule for assigning a retained item to a category. State whether the categories and rule were chosen before inspecting results. |
| Diversity outcome | For each run and policy, record the number of distinct declared categories represented among retained items, the retained count, and the category assignments needed to audit that count. This is category coverage, not a general measure of diversity. |
| Quality outcome | Separately record the scalar score definition, direction, aggregation, and per-run values for each policy. Do not infer coverage from a score or score from coverage. |
| Comparability | Record the selection budget, starting conditions, evaluator version, and pairing or randomization for each run. Explain differences and missing runs; unequal budgets or changed evaluators prevent a like-for-like policy claim. |
| Uncertainty | Report per-run differences and the number of independent runs. State the uncertainty method and its assumptions, including the unit of resampling if used. If the evidence cannot support an interval, say so. |
| Provenance and review | Identify immutable inputs, code, evaluator, outputs, and their digests; record an independent review of those identities and calculations. A digest identifies bytes when checked against a trusted value; it does not prove authenticity or correctness. |
| Negative control | Include a score-only change with unchanged selected identities and category assignments. It may change the quality result but must not be described as a change in category coverage. Check the identities and assignments, not merely a scalar summary. |

## Fictional qualification

Imagine two archive policies evaluated under the same declared budget. A
reviewer receives only their scalar score summaries. That record is
**insufficient** to establish a coverage change: it contains no independent
category definition, assignments, per-run comparisons, or uncertainty. A
higher scalar score alone cannot establish greater coverage.

A complete record could support the narrower claim that the declared category
coverage differed under the specified comparison, if the independent evidence
and review support it. It would not by itself establish improved overall
quality, causal generalization to other settings, or reproduction of a
published system. The score-only negative control is a check on interpretation;
it does not establish the validity of the category definition or the evaluator.
Missing, ambiguous, inconsistent, or unverifiable evidence leaves the claim
unqualified. This proposal supplies no sample results and makes no empirical
claim.
