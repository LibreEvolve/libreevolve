# Resilient routing (engineering preview)

This offline task uses four synthetic ISP-like topologies. It is inspired by
Fault2Flow, not a reproduction of its experiments or a prediction about live
networks. There are no packets, queues, timing measurements or network calls.

Run `libreevolve init --problem resilient_routing_opt routing-demo` to scaffold
the training task. The editable seed uses the first minimum-hop path after each
failure. It ignores capacity and competition between demands. The standalone
`libreevolve.problems.benchmarks.resilient_routing.equal_cost` baseline instead
splits across all minimum-hop paths. Both use the same simulator.

`route(links, demands, failed)` receives tuples of `(name, u, v, capacity)` and
`(name, source, target, amount)`, plus a frozenset of failed link names. Return
up to 4096 `(demand_name, path, amount)` tuples in a list or tuple. For example,
`[('d0', ('ab', 'bc'), 3), ('d0', ('ac',), 5)]` offers eight units from a to c.
Use positive, finite ints or floats. Totals are checked exactly, using floats'
binary values. Routes must be simple and live. Disconnected demands must be
omitted; every reachable demand must be fully allocated. An invalid state
invalidates the whole evaluation.

`evaluate(code)` scores two public networks, each with 24 units of demand.
Each undirected link shares capacity across all paths in either direction.
Overload is permitted. The delivered fraction for a path is the minimum of
one and the capacity/load ratios along it. This proportional bottleneck
approximation does not redistribute unused capacity.

- `max_utilization` is the largest normal load/capacity on any link.
- `worst_throughput` is the smallest total delivery over all failure states on
  either network. Each network contributes all single-link failures and eight
  distinct double-link failures sampled with a local RNG (seed 683 plus the
  zero-based network index). Disconnected traffic delivers zero.
- `quality` is the mean of `1 / (1 + max_utilization)` and
  `worst_throughput / 24`. Higher is better.

For reporting after freezing the candidate, call `evaluate_holdout(code)` on
`libreevolve.problems.examples.resilient_routing_opt.validate` in the bundled
package. It uses two different networks under `held_out/`, not copied into the
scaffold. These are public fixtures, not secret data. Never use their results
in prompts, selection or stopping. Direct calls execute candidate Python in the
caller; the engine's local validator subprocess is not a security sandbox.
