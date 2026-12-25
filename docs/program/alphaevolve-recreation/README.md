# AlphaEvolve source-claim parity matrix

[`parity-matrix.json`](parity-matrix.json) maps each capability the AlphaEvolve
paper (arXiv:2506.13131) describes to LibreEvolve's status, the code and tests
behind it, independent verifier records and known gaps.
[`parity-matrix.md`](parity-matrix.md) is rendered from it. The matrix records
what the engineering preview implements and what has been checked. It does not
claim that LibreEvolve reproduces the paper's system or results.

## Rules

`libreevolve/tools/parity_matrix.py` enforces these rules, and
`tests/program/test_parity_matrix.py` runs it offline:

- Every code path, test file and `file::test_name` node must exist.
- Each verifier record under [`verifier-records/`](verifier-records) is pinned
  as `sha256:` followed by the SHA-256 of its LF-normalized bytes, and the pin
  must match the file. A record names the merged PR, its full merge commit
  (`git:` followed by the 40-hex id), what the check covered
  and what it does not show. `checked_heads` lists the commits the check
  named. When a check named none, it lists the merge commit.
- `implemented` needs code, at least one test and at least one verifier record
  whose outcome is `passed` or `passed_with_gaps`. `partial` and
  `not_implemented` each need at least one known gap.
- A claim counts as **verified** only when it cites a passing record. Every
  other claim renders as **unverified**, even when it has tests.
- Text may not contain absolute paths, e-mail addresses, private host names or
  credential-shaped tokens.
- The committed Markdown must match a fresh render.

## Updating

1. Edit `parity-matrix.json`. If you add a verifier record, write the record
   file and pin its hash:

   ```bash
   python -c "import sys; from pathlib import Path; from libreevolve.tools.parity_matrix import pin; print(pin(Path(sys.argv[1]).read_bytes()))" docs/program/alphaevolve-recreation/verifier-records/<file>.json
   ```

2. Regenerate the Markdown and check it:

   ```bash
   python -m libreevolve.tools.parity_matrix --write
   pytest tests/program/test_parity_matrix.py --tb=short
   ```

Add a verifier record only for a check that someone other than the change's
author ran against a merged PR. Copy its outcome and limits as they were
reported. A record must never be changed to make a claim look verified: if a
later fix needs checking again, leave the claim unverified until a new record
exists.
