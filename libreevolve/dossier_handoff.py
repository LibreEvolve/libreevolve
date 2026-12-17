"""Validate a small, offline dossier handoff manifest (version 1)."""

import json
import sys
from pathlib import Path


class ValidationError(ValueError):
    """Input does not meet the handoff contract."""


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _identifier(value, where):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValidationError(f"{where} must be a nonempty, trimmed string")
    return value


def validate(document):
    """Reject malformed manifests, duplicate identifiers and missing receipts.

    IDs are case-sensitive. Receipt IDs are unique across the manifest, while
    each receipt refers to its containing handoff by construction.
    """
    if not isinstance(document, dict) or set(document) != {"version", "handoffs"}:
        raise ValidationError("expected version and handoffs")
    if type(document["version"]) is not int or document["version"] != 1:
        raise ValidationError("unsupported version")
    handoffs = document["handoffs"]
    if not isinstance(handoffs, list) or not handoffs:
        raise ValidationError("handoffs must be a nonempty array")
    handoff_ids, dossier_ids, receipt_ids = set(), set(), set()
    for handoff in handoffs:
        if not isinstance(handoff, dict) or set(handoff) != {"id", "dossier_id", "receipt"}:
            raise ValidationError("handoff requires id, dossier_id and receipt")
        for key, seen in (("id", handoff_ids), ("dossier_id", dossier_ids)):
            value = _identifier(handoff[key], key)
            if value in seen:
                raise ValidationError(f"duplicate {key}: {value}")
            seen.add(value)
        receipt = handoff["receipt"]
        if not isinstance(receipt, dict) or set(receipt) != {"id", "recipient"}:
            raise ValidationError("receipt requires id and recipient")
        value = _identifier(receipt["id"], "receipt id")
        if value in receipt_ids:
            raise ValidationError(f"duplicate receipt id: {value}")
        receipt_ids.add(value)
        _identifier(receipt["recipient"], "recipient")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m libreevolve.dossier_handoff MANIFEST.json", file=sys.stderr)
        return 2
    try:
        with Path(args[0]).open(encoding="utf-8") as source:
            document = json.load(source, object_pairs_hook=_object,
                                 parse_constant=lambda value: (_ for _ in ()).throw(ValidationError(f"invalid constant: {value}")))
        validate(document)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"invalid handoff: {error}", file=sys.stderr)
        return 1
    print("valid handoff manifest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
