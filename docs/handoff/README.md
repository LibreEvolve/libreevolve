# Offline dossier handoff manifest

This version 1 protocol is a small, fictional handoff validation foundation.
It does not launch agents, verify delivery, authenticate recipients, validate
content, or establish scientific source parity. Identifiers are opaque,
case-sensitive, nonempty trimmed strings. Each handoff has a unique ID and
unique dossier ID; each includes a receipt with a globally unique receipt ID
and a recipient. A receipt is a declared record, not proof of receipt.
Unknown fields and duplicate JSON keys are rejected. The manifest must contain
at least one handoff.

```json
{"version":1,"handoffs":[{"id":"handoff-a","dossier_id":"fictional-paper-a","receipt":{"id":"receipt-a","recipient":"fictional-reader"}}]}
```

Validate a UTF-8 JSON file with `python -m libreevolve.dossier_handoff FILE`.
Exit status 0 means the document satisfies this contract; 1 means it does not
(or the file could not be read); 2 means the command was used incorrectly.
