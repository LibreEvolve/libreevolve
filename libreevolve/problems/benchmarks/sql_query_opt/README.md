# SQLite query rewrite example

This source-tree example scores one read-only analytical query against the
reference in `validate.py`. The query groups orders by customer and returns
`(region, order_count, amount_sum)` for customers with orders. It is intended
for offline experiments with query structure and indexes; it is not a general
SQL benchmark or proof of equivalence beyond the supplied fixtures.

## Seeded data

Each evaluation builds three in-memory SQLite databases, using Python random
seeds 0, 1, and 2. All contain four fixed customers that exercise duplicate
regions, a NULL region, NULL order amounts, and an all-NULL amount group.
Additional customers and orders vary deterministically by seed, including
negative, zero, positive, and NULL amounts and customers with no orders. Two
extra orders per fixture have no matching customer: one NULL customer ID and
one seed-specific unknown ID. The reference inner join ignores both.

The candidate must produce the exact same typed row multiset as the reference
on every fixture. Row order is ignored, but duplicates are retained. SQLite's
returned Python storage types are part of each value comparison, so, for
example, integer `1` and real `1.0` do not compare as interchangeable values.
A mismatch or execution refusal returns an invalid result with no partial
fixture scores.

## Editable seed and rewrites

`initial_programs/seed.sql` is the editable starting query. It uses the
repository's `EVOLVE-BLOCK` markers to identify the SQL region intended for
evolution. Equivalent alternatives can use a CTE to compute per-customer
counts and sums before joining to customers, or change join order and use the
existing `orders_customer` index with SQLite's `INDEXED BY` clause. Such
rewrites still have to pass all three exact-equivalence checks. A rewrite that
changes an outer/inner join's unmatched-row behavior may happen to match some
fixtures and fail another; the scorer rejects the first mismatch and discards
all accumulated measurements.

## Measurements and SQLite dependence

`steps` is the number of SQLite progress callbacks at an interval of one VM
instruction after the statement trace callback starts. It measures the
executed candidate statement while fetching results. It is repeatable for a
given query and SQLite build in the offline tests, and must be positive. The
value can vary across SQLite versions or builds.

Static `EXPLAIN` output lists a compiled program; it is not an executed
instruction count. This scorer does not infer runtime steps from `EXPLAIN`.
The callback count is runtime instrumentation, and SQLite builds may differ in
callback/trace behavior; if a candidate statement is not traced, it is refused
rather than receiving a misleading measurement. `elapsed_seconds` is measured
from the statement trace through result fetching and is observational only.
It is not a deterministic optimization score.
