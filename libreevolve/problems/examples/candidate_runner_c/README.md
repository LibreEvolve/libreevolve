# candidate_runner_c

Engineering-preview example of a compiled-language `candidate_runner` stage.
The candidate edits `solution.c`. The compiled program should print an integer
as close to 42 as possible. The seed prints 36 and scores `1/7`.

## Toolchain and `toolchain.lock`

The build system resolves the first of `clang`, `gcc` or `cc` on the forwarded
`PATH`. It runs `--version`, then compiles with
`-O2 -std=c11 -Wall -Wextra -Werror`.

`toolchain.lock` is a portable declaration of the build contract. It contains
no host paths, hostnames or compiler versions. Enforcement works like this:

1. `config.yaml` pins the lock's sha256 under `dependency_lock_sha256`. The
   hash covers the UTF-8, LF form that seeds are materialized in.
2. Before any toolchain probe, the runner hashes the candidate's
   `toolchain.lock`. A missing, linked or edited lock stops the run with
   `candidate_runner_lock_mismatch` or `candidate_runner_workspace_mismatch`.
   No compiler is started.
3. The resolved compiler's executable sha256 and `--version` output sha256 are
   **recorded but not pinned**, because compiler builds differ by host. To pin
   one machine, set `toolchain_executable_sha256` or
   `toolchain_version_output_sha256`. A different compiler then fails with
   `candidate_runner_toolchain_mismatch`.
4. If no compiler is found, the run fails with
   `candidate_runner_toolchain_unavailable` and the scorer never starts.

After editing `toolchain.lock`, recompute the pin, for example with
`sha256sum initial_programs/seed_1/toolchain.lock` on an LF checkout.

The compiler and the program run as local subprocesses. **This is not a
security sandbox.** Run this example only with a trusted toolchain `PATH`.
