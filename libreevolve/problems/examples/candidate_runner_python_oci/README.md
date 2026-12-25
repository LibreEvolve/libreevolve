# candidate_runner_python_oci

Engineering-preview example of a `candidate_runner` stage whose build and run
both happen in a digest-pinned, rootless OCI container (`oci_container_v1`).
The candidate edits `solution.py` so it prints an integer as close to 42 as
possible. The seed prints 36 and scores `1/7`.

## Isolation contract

- The image is pinned by `@sha256:` digest in `config.yaml`, `toolchain.lock`
  and `validate.py`. A lock edit fails with `candidate_runner_lock_mismatch`
  before any container starts.
- Every container gets `--pull=never`, `--network=none`, a read-only root
  filesystem, dropped capabilities and memory/CPU/PID limits. Only the build
  step mounts the workspace writable.
- The image must already be present locally. **LibreEvolve never pulls it.**
  A missing image makes the in-container toolchain probe fail
  (`candidate_runner_toolchain_unavailable`).
- A missing or non-rootless Podman/Docker runtime fails with
  `candidate_runner_oci_runtime_unavailable`.
- There is **no host fallback**. `validate.py` also scores invalid any record
  that does not show the pinned image, `network: none` and
  `pull_policy: never`.

The isolation is requested from the container runtime and kernel. LibreEvolve
has not independently audited it.

## Running the live check

The offline suite exercises this example with fakes. To run the gated live
test, an operator must first pre-pull the image named in `config.yaml` with a
rootless runtime, and then run:

```bash
LIBREEVOLVE_RUN_OCI_FIXTURE=1 pytest tests/test_examples_candidate_runner.py -k live
```

The digest is the one used by the experimental reference. It has not been
re-verified against a registry here.
