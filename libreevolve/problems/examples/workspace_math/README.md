# workspace_math

A multi-file workspace example. The seed in `initial_programs/baseline/` is a
small Python package:

| Path | Kind | Mutation |
|---|---|---|
| `main.py` | entry file, `solve()` inside an EVOLVE-BLOCK | editable inside the block |
| `pkg/helpers.py` | `base_value()` inside an EVOLVE-BLOCK | editable inside the block |
| `pkg/__init__.py` | package initializer | text member; required, and must import cleanly |
| `data/config.json` | JSON resource | text member; the validator requires its declared values |
| `assets/offset.bin` | 10-byte binary resource | immutable static member |

`initial_programs/seed_policy.yaml` names `main.py` as the primary file.
`validate.py` scores 1.0 when every declared file is present, both resources
are intact (JSON values are type-checked strictly), the workspace imports as
delivered (a real `import pkg`, `pkg.helpers` and `main`) with `solve()`
returning 42, and `solve()` depends on `pkg.helpers.base_value()`.
`check_workspace()` names the first failed check. The baseline
already scores 1.0: this example exercises multi-file loading, mutation and
evaluation, not optimization headroom.

`codebase_integration.yaml` records the hashes of the pre-marker source in
`source_setup/fixture_lib_v1/` and of the copied resources. Tests recompute
every hash.

Offline checks: `pytest tests/core/test_workspace_math_example.py`.
