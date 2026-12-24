# Candidate build inputs: language, toolchain and lock contract

`libreevolve.core.candidate_toolchain` validates what a problem author requires
of a candidate workspace **before** it is built: the declared language, the
toolchain that may be selected, and the exact bytes of dependency lock files.
It parses the declaration into frozen dataclasses, hashes materialized lock
files, validates `toolchain.lock` structure, and can optionally probe the
declared toolchain to record its identity.

It is not a build runner. It never compiles or executes candidate code; the
optional probe only runs the declared version command of a resolved toolchain
executable. Multi-language `candidate_runner` execution and the example
problems that use this contract are tracked separately (#245, #260). A local
subprocess is not a security sandbox, and a matching identity record is
evidence about one host at one time, not a reproducibility guarantee.

## Declaration: `libreevolve.candidate_build_inputs.v1`

| Field | Meaning |
| --- | --- |
| `schema` | The literal `libreevolve.candidate_build_inputs.v1`. |
| `language.family` | Identifier for the declared language family, such as `c` or `python`. A claim, not language detection. |
| `language.version` | Identifier for the declared language version or standard, such as `c11` or `3.12`. Preserved verbatim; never used to infer a compiler version. |
| `toolchain.candidates` | Nonempty list (at most 16) of bare executable names, tried in order. Path separators, leading `-` and duplicates are rejected. |
| `toolchain.version_command` | Argument list beginning with `{toolchain}`; defaults to `["{toolchain}", "--version"]`. Later arguments are literals. |
| `toolchain.executable_sha256` | Optional pin: SHA-256 of the resolved executable's bytes. |
| `toolchain.version_output_sha256` | Optional pin: hash of the normalized version output (see below). |
| `dependency_lock_sha256` | Map of safe relative candidate paths to SHA-256 digests of their exact bytes (at most 64 entries). |
| `toolchain_lock` | Optional path of a `toolchain.lock` to parse. It must also be pinned in `dependency_lock_sha256`. |

`toolchain` may be omitted when at least one dependency lock is pinned.
Unknown fields, malformed digests (anything but 64 lowercase hex characters),
unsafe paths (absolute, `..`, reserved names) and duplicate JSON object names
are rejected rather than guessed. A future incompatible meaning requires a new
schema identifier.

Example, for a C candidate whose workspace contains `solution.c` and
`toolchain.lock`. The digest is a placeholder; compute the real one from the
lock file's bytes, for example with `sha256sum toolchain.lock`:

```json
{
  "schema": "libreevolve.candidate_build_inputs.v1",
  "language": {"family": "c", "version": "c11"},
  "toolchain": {
    "candidates": ["clang", "gcc", "cc"],
    "version_command": ["{toolchain}", "--version"]
  },
  "dependency_lock_sha256": {"toolchain.lock": "<sha256 of toolchain.lock bytes>"},
  "toolchain_lock": "toolchain.lock"
}
```

## `toolchain.lock` schemas

A lock file is UTF-8 `key=value` text. Blank lines and `#` comments are
ignored, CRLF is accepted, the first entry must be `schema=`, every key of the
schema is required exactly once, values contain no whitespace, and unknown keys
are rejected.

`libreevolve.c_toolchain_lock.v1`:

```text
schema=libreevolve.c_toolchain_lock.v1
language_standard=c11
optimization=-O2
source=solution.c
output=program.exe
external_dependencies=none
```

`language_standard` is one of `c89`, `c99`, `c11`, `c17`, `c23` and must equal
the declaration's `language.version`, whose `language.family` must be `c`.
`optimization` is one of `-O0`, `-O1`, `-O2`, `-O3`, `-Os`. `source` and
`output` are distinct safe candidate paths. `external_dependencies` must be
`none`.

`libreevolve.oci_image_lock.v1` records a container image: `image` must be
pinned to an immutable `@sha256:` digest (validated by
`libreevolve.core.sandbox_oci.validate_image_reference`), and
`image_version`, `manifest_source` and `manifest_checked_at` (`YYYY-MM-DD`)
are required.

## Verification

`verify_candidate_build_inputs(workspace, inputs)` returns a
`libreevolve.candidate_build_inputs_verification.v1` record:

- Each pinned file is read from the materialized workspace and hashed. Its
  status is `match`, `mismatch`, `missing`, `link_rejected` (any symlink or
  Windows junction on the path), `not_regular_file`, `too_large` (over 1 MiB)
  or `read_error`. Only `match` passes.
- A `toolchain_lock` is parsed only after its bytes match their pin, and a lock
  that contradicts the declared language fails verification.
- With `probe=True`, the first candidate that resolves on the probe `PATH` is
  hashed and its version command runs with `shell=False`, a bounded timeout and
  a minimal environment. Version output is decoded, newlines are normalized to
  LF, and `{"stderr", "stdout"}` is hashed as sorted compact JSON, so the same
  output hashes identically on Windows, macOS and Linux. Records carry the
  executable's basename and hashes, never an absolute host path. Errors use
  the evaluator's accounting names, such as
  `candidate_toolchain_probe_timeout`.

`ok` is true only when every lock matches, the lock (if any) is valid, and the
probe (if requested) resolved a toolchain, exited 0 and matched every
configured pin. Without both identity pins, a successful probe records an
observation, not an enforced identity.

From the command line:

```bash
python -m libreevolve.core.candidate_toolchain WORKSPACE build_inputs.json [--probe-toolchain] [--timeout-sec 10]
```

It prints the verification record as JSON and exits 0 when verification
passes, 1 when it fails, and 2 for an invalid declaration.

Do not put secrets, private paths or personal data in declarations or locks. If
origin, licensing or integrity of a toolchain matters beyond these hashes,
verify it through a separate trusted process.
