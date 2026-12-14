# Fictional feedback evidence gate

This is a standalone fictional example for deciding whether already-recorded
qualitative feedback is usable as evidence. It is not a model, a quality
measurement, or a reproduction of a research system. It makes no model calls,
reads no candidate code, and is independent of numeric scores. All examples
below are invented. The gate accepts only structured evidence indicators, not
free text; it does not judge whether a claim is true.

For each record, the indicators must be literal booleans:

* `specific`: identifies a concrete observation.
* `supported`: points to an observation already recorded in the fictional case.
* `actionable`: states a possible next step.
* `contradictory`: contradicts the recorded observation.

Accept exactly when the first three are true and `contradictory` is false.
Otherwise discard. Missing, extra, or non-boolean indicators are invalid and
raise an error, rather than being silently interpreted as evidence. Numeric
scores are not inputs to this rubric. This policy is illustrative; it does not
establish the quality, reliability, or accuracy of real feedback.

Run the deterministic checks from the repository root:

```sh
python -m unittest discover -s docs/research/2506.13131/feedback-rubric -p 'test_*.py'
```
