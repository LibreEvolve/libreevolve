# Offline end-to-end demonstration and independent export verification

This page describes `tools/e2e_offline_demo.py` and
`libreevolve.export_verification` (issue #279). Together they run a short
optimization, export the best artifact and check that export again in a fresh
process. The whole run is offline, and **it is not a live-model result.**

## Run it

```bash
python tools/e2e_offline_demo.py --workdir /tmp/le-e2e --install venv --source .
```

To test a built wheel instead of the working tree:

```bash
python -m build --wheel
python tools/e2e_offline_demo.py --workdir /tmp/le-e2e-wheel --install venv --wheel dist/libreevolve-0.1.0-py3-none-any.whl
```

The offline test runs the same demonstration and the negative cases:

```bash
pytest tests/integration/test_alphaevolve_minimal.py --tb=short
```

## What happens

For each of two bundled problem families, `circle_packing` (geometry) and
`sorting_network_8` (combinatorial), the demo does six things:

1. **Install.** It creates a fresh virtual environment and installs
   LibreEvolve into the venv's own site-packages, either from a wheel or by
   copying a working tree's package. The parent interpreter's site-packages
   supply only the runtime dependencies, and nothing is downloaded. The
   receipt records where `import libreevolve` resolved.
2. **Prepare.** It copies the installed bundled problem into the work
   directory. It also stages a reference bundle: the problem's `validate.py`
   saved as `verify.py`, kept outside every directory a candidate can write.
   Before the run, it pins the seed workspace digest and the reference bundle
   digest.
3. **Run.** It runs the real `libreevolve run` Click command for one
   generation in a child process, with a scripted local provider in place of
   the Codex lane. The provider replays one fixed, hand-written improvement of
   the seed: a larger circle radius, or Batcher's 19-comparator network. In
   that process every socket connect and DNS lookup raises.
4. **Export.** `export_best_artifact` checks the following before it writes
   anything:
   - the run completed;
   - the on-disk `best_workspace` matches the run manifest's tree hash;
   - a history program has exactly those files.

   It then copies the workspace, `manifest.json` and `history.jsonl` and
   writes `export_manifest.json` (`libreevolve.verified_export_manifest.v1`).
5. **Verify.** A fresh `python -I` process runs
   `libreevolve.export_verification verify`. It reads only the export, the
   problem copy and the reference bundle; it never sees the run's in-memory
   state. Its checks run in order and stop at the first failure.
6. **Receipt.** The verifier writes a receipt for each family
   (`libreevolve.export_verification_receipt.v1`). The demo also writes a
   summary (`libreevolve.e2e_offline_demo_receipt.v1`) to `e2e_receipt.json`.

## Verifier checks

| Check | Fails with |
| --- | --- |
| Export manifest schema and fields | `export_manifest_malformed` |
| Exported file set, per-file SHA-256, tree hash, canonical `workspace_sha256` | `artifact_digest_mismatch` |
| Copied `manifest.json` / `history.jsonl` against their recorded digests | `run_manifest_digest_mismatch`, `run_history_digest_mismatch` |
| Run manifest records a completed run and export, the same tree hash, primary metric and problem name | `manifest_inconsistent` |
| `parent_id` chain from the best program to a seed, increasing generations, the best program's files and score in history | `lineage_inconsistent` |
| Seed record digest; the problem directory's seed recomputed now (and its `seed_policy.yaml` digests, if declared); optional expected pin | `seed_digest_mismatch` |
| Reference bundle digest against the expected pin | `reference_pin_mismatch` |
| Pinned reference verifier (`libreevolve.core.reference_verifier`) | `reference_rejected` (with the verifier's own typed reason), `reference_invalid` |
| Recomputed score against the claimed score (tolerance `1e-9`) | `score_mismatch` |

The receipt lists every check that ran. The candidate is executed only after
every digest, lineage and seed check has passed.

## What this demonstrates

- The installed package can run the real `run` command end to end offline,
  and the result improves on the seed for both families.
- The export is bound to the run's records by digests. A tampered artifact,
  run manifest, history file, lineage, claimed score, seed or reference
  bundle fails with a typed reason.
- A fresh process can reproduce the claimed score from the exported bytes
  using a hash-pinned reference verifier.

## What this does not demonstrate

- **No live or paid model was used.** The provider replays a fixed program,
  so this says nothing about model behaviour, search quality, sample
  efficiency or cost.
- **Not a security sandbox.** Candidates, validators and the reference
  verifier run as local host subprocesses with the user's permissions.
- **Network blocking is partial.** The socket guard covers only the demo's
  driver processes and the test process. The validator and
  reference-verifier processes they launch are not guarded; they run the
  bundled stdlib-only verifiers.
- **Consistent forgery is not ruled out.** Someone who rewrites every run
  record, the export manifest *and* the expected pins consistently is not
  detected. The pins are only as trustworthy as where you keep them.
- **The reference verifier is not new code.** Both families' reference
  verifier is their bundled `validate.py`. It runs through the separate
  reference path, with the candidate in its own `python -I` process. These
  problems have no separate held-out reference cases.

## Follow-up

There is no `libreevolve` subcommand for export verification yet. `cli.py` is
owned by another change. Use `python -m libreevolve.export_verification
export|verify` or the tools script until a CLI entry is added.
