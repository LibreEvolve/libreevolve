# candidate_runner_rust

This offline example evolves a dependency-free Rust program in `src/main.rs`. A local `rustc` builds the candidate and the existing `candidate_runner` stage executes it. The pinned `toolchain.lock` records the build contract; compiler identity is observed per host and is not pinned. Host subprocesses are not a security sandbox.
