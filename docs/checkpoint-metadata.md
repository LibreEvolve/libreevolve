# Checkpoint identity metadata

`CheckpointMetadata` is a versioned, immutable value object for recording
opaque identity strings. `to_json()` and `from_json()` provide deterministic,
offline metadata roundtrips. Version 1 requires tokenizer, base, policy,
optimizer, rollout, reward-transform, archive, task and evaluator identities.
Unknown, missing and duplicate fields are rejected. Same-task comparisons must
match both task and evaluator identities exactly.

These identifiers are claims supplied by the caller, not authenticated hashes.
This contract does not read, write, validate, recover, or execute checkpoints,
nor establish integrity, reproducibility or training results. Do not put secrets
or private evaluator details in metadata. Tests use fictional identifiers only.
