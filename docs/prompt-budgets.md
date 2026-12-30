# Prompt budgets and prompt mutations

This page describes how `PromptSampler` fits a prompt into a configured
budget, and how `PromptDatabase` accepts prompt mutations. Everything here is
local and deterministic; none of it makes model requests.

## Inspect a seed prompt

```sh
libreevolve inspect-prompt my_problem
libreevolve inspect-prompt my_problem --config profile.yaml --generation 0 --json
```

This engineering-preview command measures the first unevaluated seed (including
multi-file workspaces), without inspirations, plugins, evaluation, a run directory
or a model backend. Only generation 0 is supported. The optional YAML profile
can override the problem's `config.yaml`, for example with
`prompt_max_estimated_tokens: 500`. The result does not predict a later run's
parent selection or feedback.

`--json` emits `libreevolve.cli_inspect_prompt.v1`. In `sections`, each template
field has its packed `chars` and `estimated_tokens` (one token per four characters,
rounded up), `occurrences` and total `rendered_estimate_chars` after formatting.
Only fields present in the template appear. Provider counts are `null` offline.
`packing.decisions` lists optional sections replaced by omission markers. Section
lengths precede the final whole-prompt cap. `final_truncated_sections` maps each
field cut by that cap to `partial` if some rendered characters remain across its
occurrences, or `removed` if none remain. Text output lists the same fields under
`Final cap`. A cut affecting only template literals leaves the map empty.
Use `final_truncated`, `prompt_chars` and `estimated_tokens` for the final result,
not the sum of section estimates.

Neither format prints prompt text. `holdout_guard` is `passed` when the configured
partition or labels were checked and `not_active` when neither is present. A guard
failure exits nonzero without printing a report or the matched content.

## Budgets

A budget is configured with `prompt_max_chars` and/or
`prompt_max_estimated_tokens` (the sampler fields `max_prompt_chars` and
`max_prompt_estimated_tokens`). Without a budget, prompts are rendered exactly
as before: the characterization tests in
`tests/core/test_prompt_characterization.py` pin the default bytes.

When a budget is set, the sampler:

1. Reserves room for any **protected notices** (see below).
2. Renders the template. If it is over budget, the section packer replaces
   optional sections with a short omission marker one at a time, in the
   order given by `prompt_section_drop_order()`:
   largest priority number first, ties broken by section name. With default
   priorities that is `mutation_mode`, `recent_failures` (which carries the
   failure-memory reminders), `inspirations`, `extra_context`, `context`,
   `parent_feedback`, `parent_metrics`, `parent_score`. A context policy's
   `section_priorities` change the order.
3. Never omits the required channels `task`, `parent_code` and
   `mutation_instructions`. If those alone exceed the budget, a final
   middle-truncation keeps the start of the prompt and the `[TASK]` tail.
4. Appends the protected notices after the cap, untouched.
5. Runs the held-out leak guard (`holdout_guard`) on the final text, so a
   budget can never skip it.

Every build records `last_metadata["section_budget"]`
(`libreevolve.prompt_section_budget.v1`): per-section characters, estimated
or provider token counts, SHA-256 digests and each packing decision. Section
`chars` and token counts describe the unformatted value once;
`formatted_occurrence_chars` records the length of each rendered occurrence,
including precision, conversion and padding. The parallel `plain_occurrences`
flags identify direct fields such as `{task}` whose lengths must equal `chars`.
`formatted_occurrence_deltas` records each rendered length minus `chars`,
including negative differences from precision; validation checks every length
against its raw length and signed difference. Reports without these differences
retain their earlier validation rules.
Validation also checks the token estimate against the raw character count.
`rendered_estimate_chars` is the sum of the occurrence lengths. Template
overhead counts only literal characters. Older reports without
occurrence lengths retain their original validation rules.
`validate_prompt_section_budget_report()` re-checks a persisted report and
returns stable issue codes, for example
`packing_decision_omits_required_section`.

## Protected notices

`PromptSampler(protected_notices=(...))` appends a `[PROTECTED NOTICES]`
block after the template. `IMMUTABLE_EVALUATOR_NOTICE` is a ready-made
notice saying that the evaluator and held-out cases are immutable and out of
scope. Notices must be display-safe and secret-free. Their characters (and
provider tokens, when a token counter is set) are subtracted from the budget
before packing. A budget too small to hold them raises
`PromptTemplateError`; the notices are never cut. They are opt-in, so default
prompts are unchanged.

## Failure memory

Failure-memory reminders are redacted and injection-neutralised when
recorded and imported, and the rendered section is redacted once more. The
section is bounded by `failure_memory_top_k` and the per-reminder cap.
`failure_memory_retrieval` metadata records `rendered_chars` and whether the
render-time pass changed anything (`render_redacted`).
Failure records whose error, diff error, evaluation summary, mutation text or
changed files carry a held-out label are never indexed or imported.

### Negative failure sampling

`NegativeFailureMemory` (`libreevolve/population/negative_failure_memory.py`)
is an opt-in store of failed attempts, passed as
`PromptSampler.build(negative_failure_memory=...)`. Its
`NegativeSamplingPolicy` defaults to `enabled: false`. When it is disabled, or
no memory is passed, the prompt and its metadata are byte-identical. The policy
declares the following settings:

- `capacity` (at most 4096), with `oldest` or `least_frequent` eviction;
- `max_examples` (at most 16) and `max_prompt_chars` (at most 8000);
- `max_feedback_chars`;
- `selection`: `recent`, `frequent`, `relevance` or `seeded_random`;
- `seed`.

Attempts are deduplicated by `mutation_sha256`, with a hash of the mutation
text as the fallback. Each attempt keeps a typed failure reason, a sanitized
feedback excerpt, and bounded program and parent IDs. Records that carry
held-out labels, or held-out text or paths found by a `HoldoutLeakGuard`, are
refused. `snapshot()` and `restore()` round-trip the entries and the seeded RNG
state as `libreevolve.negative_failure_memory.v1`. `restore()` refuses a
different policy or a tampered digest. It re-checks entries for held-out
evidence. The memory is not yet wired into the run loop's config or
checkpoints.

## Prompt mutations

`parse_prompt_mutation_response(response, parent_context_policy=...)`
accepts either plain template text (returned verbatim) or a JSON object
with `schema` (`libreevolve.prompt_mutation_response.v1`, optional),
`template` and optional `context_policy`. A response whose first non-blank
character is `{` is always parsed as JSON. Rejections raise
`PromptMutationResponseError`, a `PromptTemplateError` subclass with a stable
`code`: `empty_response`, `malformed_json`, `duplicate_field`,
`unsupported_fields`, `unsupported_schema`, `missing_template`,
`invalid_template` or `invalid_context_policy`.

`PromptDatabase.mutate(parent_id, template, generation, ...)` adds the child
with a deterministic `prompt-mut-<generation>-<child_index>-<digest>` id
(`prompt_id_scheme()` reports `prompt_mutation_sha256_v1`). An invalid template
or policy, or a template that drops a placeholder the parent used, is written
to `prompt_history_invalid.jsonl` as a redacted, 500-character-bounded
`reject` record. The parent then gets one penalty use at the lower reward
bound, and `mutate` returns `None`.
