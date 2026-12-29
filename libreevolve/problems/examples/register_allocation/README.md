# SSA register allocation (engineering preview)

```sh
libreevolve init --problem register_allocation ./register-task
libreevolve benchmark verify register_allocation
```

The offline reference command verifies the bundled seed by default, or takes
an explicit `--candidate` file. `allocate(case)` receives the derived weighted
interference graph as plain Python data and must assign each live range a
register index or `None` for a spill. Interfering ranges cannot share a physical
register. The deterministic seed uses optimistic Chaitin–Briggs-style
simplify/select, with weighted potential spill selection and a preference
for legal colors that save copies. It does not rewrite or split ranges.

Each control-flow fixture runs with 4, 8, and 12 registers. Its phi-free SSA
uses fixture-supplied loop depths: each definition, use, and potential copy
saving is weighted by `10 ** loop_depth`. Costs are exact integers. The
validator reports spill cost, move savings, and their difference. The bounded
search score is `(all_spill_cost - total_cost) / (all_spill_cost + all_move_weight)`
using sums over the split. The public reference gate requires a valid allocation
on every public case and a positive score; spilling everything scores zero.

`held_out/validate_holdout.py` exposes `evaluate_holdout(allocate)` for explicit
post-search evaluation of a trusted callable on a separate CFG set. These
fixtures are public repository content, but not copied into scaffolded tasks
or the public reference bundle and not used in prompts, fitness, or stopping.
Local evaluation is not a security sandbox. The benchmark does not model real
compiler IR, phi nodes, register classes, or actual machine execution.
