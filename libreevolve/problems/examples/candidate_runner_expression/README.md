# candidate_runner_expression

Engineering-preview example of a `mode: candidate_runner` stage for a
non-Python candidate. The candidate is `solution.expr`, an arithmetic
expression. It should evaluate as close to 42 as possible. The seed `6 * 6`
scores `1/7`.

- **Build** (`expression_copy`): the host Python copies `solution.expr` to
  `build/program.expr`. That file is the recorded artifact.
- **Run** (`expression`): the host Python evaluates the artifact with no
  builtins. A candidate that calls `__import__`, `open` or similar exits non-zero
  and is never scored.
- **Score**: `validate.py` reads `stage["candidate_runner"]`. It accepts only a
  completed host record with exit code 0 and finite, untruncated output.

No external toolchain is needed, so this example runs on every platform. Both
steps are local subprocesses. **This is not a security sandbox.**
