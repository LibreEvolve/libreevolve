# Fictional feedback evidence gate

This standalone fictional rubric decides whether already-recorded qualitative
feedback is usable as evidence. It is an illustrative policy, not a model,
quality measurement, or reproduction of a research system. It requires no model
calls, candidate code, or private data. It is independent of numeric scores.
The indicators below describe invented records; they do not establish that a
claim is true.

Each record has four literal boolean indicators:

* `specific`: identifies a concrete observation.
* `supported`: points to an observation already recorded in the fictional case.
* `actionable`: states a possible next step.
* `contradictory`: contradicts the recorded observation.

Accept exactly when `specific`, `supported`, and `actionable` are true and
`contradictory` is false. Discard every other valid combination. A record with
missing, extra, or non-boolean indicators is invalid and must be rejected rather
than silently interpreted as evidence. A numeric score is not an input.

| Specific | Supported | Actionable | Contradictory | Result |
| --- | --- | --- | --- | --- |
| true | true | true | false | accept |
| false | true | true | false | discard |
| true | false | true | false | discard |
| true | true | false | false | discard |
| true | true | true | true | discard |
| true | true | true | missing | invalid |
| 1 | true | true | false | invalid |

These examples are fictional and do not measure real feedback accuracy.
