# Per-role LLM routing

`Config.llm_role_routes` (passed to `LLMEnsemble(role_routes=...)` by
`build_llm`) gives each of the five call role families its own route:

```yaml
llm_role_routes:
  planner:     {backends: [0]}
  mutation:    {backends: [0, 1]}                      # ensemble bandit over 0 and 1
  critique:    {backends: [2], fallback: false}
  feedback:    {backends: [3, 4], weights: [3, 1]}     # seeded weighted sampling
  meta_prompt: {backends: [5], max_calls: 20}
```

| Field | Meaning |
| --- | --- |
| `backends` | Required. Backend indices this role may reach, no duplicates. |
| `weights` | Optional. One positive finite weight per backend; selects by a seeded weighted draw instead of the ensemble strategy. |
| `fallback` | Optional. Overrides `llm_fallback` for this role. |
| `max_calls` | Optional. Logical `generate` calls allowed for the role family. |

- Role labels map to a route by their prefix before `:`, so `feedback:correctness`
  and `feedback:style` share the `feedback` route and its `max_calls`.
- Only `mutation`, `critique`, `feedback`, `meta_prompt` and `planner` are routable.
  Unknown roles raise `UnknownLLMRoleError`; bad weights raise
  `InvalidRoleRouteWeightError`; other shape errors raise
  `InvalidRoleRouteError`. `Config` wraps them in `ConfigError` with the typed
  error as `__cause__`.
- A role may be configured in `llm_role_routes` or `llm_role_backend_indices`,
  not both.
- Weighted draws are deterministic for a given `selection_seed` (else the
  `config.seed`-derived bandit seed, else `0`). Per-role draw counters and
  per-role, per-backend selection counts are saved as
  `scheduler_state["role_routing_state"]`
  (`libreevolve.llm_role_routing_state.v1`) and restored on resume. A
  snapshot saved with different routes or a different seed is refused.
- Every routed call record carries `role_route`
  (`libreevolve.llm_role_route.v1`) next to its existing `role`,
  `backend_idx`, `backend_name` and usage fields.
  `LLMEnsemble.role_routing_summary` reports the routes, selections and the
  per-role usage accounting.
- With no routes configured, scheduler snapshots and call records are
  byte-identical to an ensemble without this feature (pinned by a golden test).

## Evidence scope

`tests/llm/test_role_routing.py` uses scripted fake backends to show that each
role reaches only its configured backends. This is offline routing evidence.
It does not verify that distinct live model routes behave differently, and it
makes no provider calls.

## Follow-up

`core/loop.py` already passes `mutation` and `meta_prompt`, and
`core/feedback.py` passes `feedback:<grader>`. Nothing in the run loop emits a
`planner` or `critique` call yet, and the run manifest's config summary in `core/loop.py` does not list
`llm_role_routes`. Both belong to the loop's owner.
