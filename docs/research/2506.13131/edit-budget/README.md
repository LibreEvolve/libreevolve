# Fictional edit-strategy budget declarations

This independently designed schema distinguishes search/replace, full-code, and
adaptive labels. Each arm declares the same ordered seeds, fictional model,
model-call budget and evaluator-call budget; these units are separate and are
not interchangeable. Validate with:

```
python -m libreevolve.tools.edit_budget_design docs/research/2506.13131/edit-budget/fictional.json
```

These are fictional declarations, not observed expenditure, execution results,
artifact integrity, or a scientific comparison. The validator does not translate
or apply candidate code, run search, train, benchmark, or call a provider. It
cannot establish that any declared budget was honored. The underlying paper is
[AlphaEvolve v1](https://arxiv.org/abs/2506.13131); the schema and values are
engineering choices, not a claim about its internal implementation.
