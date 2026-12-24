# Seed digests in `seed_policy.yaml`

A problem's `initial_programs/seed_policy.yaml` can pin the exact content of
each seed. `load_problem` reads the seed bytes, computes each seed workspace's
canonical SHA-256 and compares it with the declared value before the problem
is returned. No candidate, evaluator or model runs during this check.

```yaml
# initial_programs/seed_policy.yaml
seed_digests:
  seed.py: <64 lowercase hex characters>
require_seed_digests: true   # optional, default false
```

- Keys are top-level `initial_programs` entry names: a seed file such as
  `seed.py` or a seed workspace directory such as `ws`.
- Values are the `workspace_sha256` of that seed workspace, the same digest
  `ArtifactIdentity.from_problem_seed` and the run manifest's
  `workspace_sha256` use. Only 64 lowercase hex characters are accepted.
  Compute one with:

  ```python
  from libreevolve.problems.abstractions import problem_seed_workspace, workspace_sha256
  from libreevolve.problems.loader import load_problem

  problem = load_problem("my-task")
  print(workspace_sha256(problem_seed_workspace(problem, 0)))
  ```

Failures raise `SeedDigestError` (a `ValueError`) whose `code` is a
`SeedDigestFailure`:

| Code | Meaning |
| --- | --- |
| `seed_digest_mismatch` | The seed's bytes no longer match its declared digest. |
| `declared_seed_missing` | A digest is declared for a seed that was not loaded (absent or excluded by the policy). |
| `seed_digest_undeclared` | `require_seed_digests` is true and a loaded seed has no declared digest. |

Malformed declarations (bad digest spelling, nested paths, non-boolean
`require_seed_digests`) are rejected as ordinary policy errors. When digests
are declared, each seed source record gains `seed_sha256` and
`seed_digest_status` (`verified` or `undeclared`). The run manifest
(`problem.seed_sources`) and each seed history row carry both fields. Both are
optional and additive: records without them validate as before. When present,
the run database checks them strictly. `seed_sha256` must be a 64-character
lowercase hex digest, the status must be one of the two values, and
`verified` requires `seed_sha256`. A malformed value fails with
`StrictJsonlError` at run start and when a saved manifest is restored.

A matching digest says the seed is unchanged since it was declared. It does
not say the seed is valid for the evaluator, correct or safe to run.
