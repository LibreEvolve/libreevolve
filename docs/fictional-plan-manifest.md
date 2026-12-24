# Fictional plan manifest validation

`python -m libreevolve.tools.plan_manifest path/to/plan.json` checks a local JSON
manifest of declared logical names. It exits zero only when the structure is
valid. The four top-level arrays are `fields` and `nodes` (unique nonempty
strings), `views` (objects with a unique `name` and a `fields` array), and
`edges` (objects with `kind`, `source`, and `target`). Kinds are `parent` and
`blocks`; endpoints must be distinct declared nodes. Duplicate keys, names,
references, and edges are rejected. See `tests/fixtures/plan_manifest/valid.json`
for a fictional example.

This is an offline consistency check, not a Projects integration, a deployment
plan, or proof of acceptance by any external service. It performs no network
requests or changes to projects, fields, views, or settings. It does not establish
that the declared relationships match any real-world state.
