# Evaluator artifact source identity

`libreevolve/core/artifact_source_identity.py` is the boundary the evaluator
uses when it copies a file out of a temporary candidate workspace into
`evaluator_artifacts/`. It has two entry points.

- `select_artifact_sources(root, include, exclude, *, max_files, max_entries)`
  walks the candidate root iteratively, matches relative POSIX globs, and
  records a selection-time identity (device, inode, link count, size, mtime,
  ctime) for each regular file and its ancestor directories. Links and Windows
  reparse points are skipped as `link_not_followed`. Enumeration is bounded by
  `max_entries` (default 100,000); an overflow or scan error rejects the whole
  selection, so the result never depends on filesystem enumeration order.
- `read_selected_artifact(selection, *, max_bytes, expected_sha256=None)`
  re-opens the file relative to an anchored directory descriptor with
  no-follow and non-blocking flags (or native handles on Windows), reads at
  most `max_bytes + 1` bytes (`max_bytes` is capped at 64 MiB), and compares
  the open-time and post-read identities. Any drift, link swap, FIFO swap,
  over-budget read or missing identity field discards the bytes.

## Statuses

| Status | Bytes returned | Meaning |
| --- | --- | --- |
| `verified` | yes | Identity unchanged from selection through the read. |
| `shared_file` | yes | Verified, but the inode is hard-linked; aliases are listed (at most 32). |
| `platform_limited` | no | The host cannot supply the identity fields or anchored open needed to verify. |
| `source_identity_drift` | no | The file, an ancestor or the root changed. |
| `link_rejected` | no | A link or reparse point was met while opening. |
| `read_error` | no | The open, read or post-read stat failed. |
| `budget_exceeded` | no | The selected size exceeds `max_bytes`. |
| `digest_mismatch` | no | The verified bytes do not match `expected_sha256`. |

## Digests

Verified reads carry `content_sha256`, the SHA-256 of the bytes read, computed
with `bytes_sha256` from `libreevolve/problems/abstractions.py`.
`ArtifactSourceReadResult.artifact_identity(name, role)` returns an
`ArtifactIdentity` for those bytes and refuses unverified results.
`expected_sha256` must be canonical: 64 lowercase hex characters, validated by
`ArtifactIdentity`. Uppercase, prefixed or truncated digests raise
`ValueError` rather than being normalized.

## Evaluator records

Each retained `evaluator_artifacts` file record now carries
`source_identity`, `source_identity_status` and `shared_file`; skips caused by
source checks carry the same fields. The record's `sha256` still covers the
stored (possibly redacted) bytes. Collection metadata records
`source_read_max_bytes`, `source_read_cap_bytes`, `source_read_cap_applied` and
`source_read_cap_policy`, so a configured budget above the read cap is visible.
Metadata never contains the absolute candidate path.

## Limits

These checks narrow time-of-check/time-of-use races for evaluator copy-out.
They are not a security sandbox: local subprocess execution remains
unsandboxed, and a verified identity says nothing about whether the content is
correct or safe. `platform_capabilities()` reports what the current host
supports.
