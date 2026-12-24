# workspace_math fixture source setup

This directory records the pre-marker source shape of the `workspace_math`
smoke fixture. It is a small local fixture written for this example, not a
third-party upstream project.

The evolvable workspace under `initial_programs/baseline/` is this source with
canonical Python `# EVOLVE-BLOCK-START/END` marker lines added around
`main.py:solve` and `pkg/helpers.py:base_value`; no other line differs.

The binary asset `assets/offset.bin` is recorded here only by its SHA-256 in
`../../codebase_integration.yaml`; its bytes ship once, in the baseline
workspace.
