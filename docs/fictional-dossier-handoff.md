# Fictional dossier handoff manifest

The standalone offline command checks declarations in a fictional manifest. It
uses only the Python standard library and does not dispatch agents, deliver
anything, read dossiers, validate evidence, or establish scientific parity.

## Version 1 contract

A UTF-8 JSON object contains exactly `format`, `handoffs`, `dossiers`, and
`receipts`. The format is `fictional-dossier-handoff-v1`. The other fields are
arrays of objects with exactly these fields:

- `handoffs`: `id`, `dossier_id`;
- `dossiers`: `id`;
- `receipts`: `id`, `handoff_id`, `dossier_id`.

Every identifier is a case-sensitive string beginning with an ASCII letter or
digit, followed by zero or more ASCII letters, digits, periods, underscores or
hyphens. IDs are unique within their respective arrays. There must be at least
one handoff. Each handoff references a declared dossier, every dossier is
referenced by at least one handoff, and a dossier may serve multiple handoffs.
Each handoff has exactly one receipt, whose handoff and dossier IDs must match
that handoff's declared binding. Unknown references, extra or missing fields,
duplicate JSON object keys, nonstandard JSON constants and malformed JSON are
rejected.

## Local example

From the repository root, create and validate a fictional manifest:

```sh
cat > /tmp/fictional-handoff.json <<'JSON'
{
  "format": "fictional-dossier-handoff-v1",
  "handoffs": [{"id": "handoff-1", "dossier_id": "dossier-1"}],
  "dossiers": [{"id": "dossier-1"}],
  "receipts": [{"id": "receipt-1", "handoff_id": "handoff-1", "dossier_id": "dossier-1"}]
}
JSON
python -m libreevolve.tools.dossier_handoff /tmp/fictional-handoff.json
```

A valid manifest prints `{"handoffs": ["handoff-1"], "valid": true}` to
standard output and exits 0. Handoff IDs are sorted, so row order does not
change the result. Invalid input or an unreadable file prints `invalid manifest`
to standard error and exits 1; it produces no success output. The result checks
internal consistency only: declarations are not evidence of actual delivery,
dossier contents or source parity.
