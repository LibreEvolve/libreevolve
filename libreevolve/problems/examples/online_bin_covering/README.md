# Online bin covering (engineering preview)

```sh
libreevolve init --problem online_bin_covering ./cover-task
libreevolve benchmark verify online_bin_covering
libreevolve benchmark verify online_bin_covering --candidate ./cover-task/initial_programs/seed.py
```

Unlike bin packing, the goal is to **maximize** the number of bins reaching
unit load. `place_item(item_size, open_bin_loads)` sees a `Fraction` and a
read-only tuple of current loads. Return `None` to open a bin or a zero-based
plain `int` to add to one. A bin closes immediately at or above one. Its
overshoot stays in that bin, and the remaining indices compact. The Next Fit
seed leaves at most one bin open. Edit only its marked policy block.

The four public streams pair uniform and Weibull draws (scale 0.4, shape
1.5) at lengths 128 and 256. Each uses a local seeded RNG. Draws are rounded
to thousandths and clipped to 1–999 thousandths. For each stream the score is
`covered_count / floor(total_volume)` (one if the bound is zero). This is an
upper bound on the **count**, not the exact offline optimum or a worst-case
competitive guarantee. `mean_ratio` weights streams equally; `worst_ratio`
reports the smallest observed ratio. An invalid placement rejects the run.

Search and CLI verification both require `place_item`. The pinned CLI
verifier sends one item and the current loads to a separate candidate
process. It waits for a decision before drawing the next item and never
sends the distribution, seed, length or future items. A fresh scoring
process replays the decisions and requires a positive mean. A candidate
that supplies only a precomputed trace is rejected. The public streams
can still be memorized; local Python execution is not a security sandbox.

For a separate check after search, pass fresh candidate source or a fresh
policy to `evaluate_holdout` in `held_out/validate_holdout.py` from the
bundled example. It uses longer streams with distinct seeds. These are public
repository data, not secret cases. They are excluded from the scaffold,
reference bundle, prompts, search scoring and stopping decisions.
