# Compiler pass ordering microbenchmark

Edit `initial_programs/seed.py` to choose an ordered tuple of up to four
supported passes. The deterministic integer SSA/DAG simulator supports constant
folding, common subexpression elimination, dead code elimination, and
loop-invariant motion. Repeated pass names are allowed and count toward the
four-pass limit.

`validate.evaluate(code)` obtains the pass sequence from `choose_passes()`. It
applies the policy to fresh graph copies, runs each candidate and reference on
the same fixed training inputs, and rejects the policy if any output differs.
Only after every comparison succeeds does the validator report operation-cost
savings and code-size reduction. The candidate supplies no reference outputs
or costs. `evaluate_holdout(code)` reports on a distinct deterministic set kept
outside training inputs; do not use that reporting result to tune a policy.

The simulator models Python unbounded integer arithmetic. Add, subtract and
negate cost one simulated cycle, multiplication costs two, and constants cost
zero. Code size is the number of graph nodes. A preheader runs once and body
operations run once per configured iteration. These are deliberately small
synthetic graphs and a simple cost model: the figures do not predict compiled
machine code, real hardware timing, memory behavior, or performance on other
programs. Finite equivalence checks establish agreement only on the supplied
corpus and inputs. Candidate code runs locally with validator privileges; this
engineering preview is not a sandbox.
