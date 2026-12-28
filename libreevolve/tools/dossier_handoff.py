"""Validate fictional dossier handoff manifests without performing delivery."""

import argparse
import json
import re
import sys
from pathlib import Path

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _object(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("invalid object")


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def _rows(value, fields):
    if not isinstance(value, list):
        raise ValueError("expected list")
    rows = {}
    for row in value:
        _object(row, fields)
        for field in fields:
            _identifier(row[field])
        identifier = row["id"]
        if identifier in rows:
            raise ValueError("duplicate identifier")
        rows[identifier] = row
    return rows


def validate(manifest):
    """Return a canonical result for a valid manifest or raise ValueError."""
    _object(manifest, ("format", "handoffs", "dossiers", "receipts"))
    if manifest["format"] != "fictional-dossier-handoff-v1":
        raise ValueError("unsupported format")
    handoffs = _rows(manifest["handoffs"], ("id", "dossier_id"))
    dossiers = _rows(manifest["dossiers"], ("id",))
    receipts = _rows(manifest["receipts"], ("id", "handoff_id", "dossier_id"))
    if not handoffs:
        raise ValueError("empty handoffs")
    if {row["dossier_id"] for row in handoffs.values()} != set(dossiers):
        raise ValueError("unknown or unreferenced dossier")
    bound = set()
    for receipt in receipts.values():
        handoff_id = receipt["handoff_id"]
        if (handoff_id not in handoffs or handoff_id in bound
                or receipt["dossier_id"] != handoffs[handoff_id]["dossier_id"]):
            raise ValueError("invalid receipt binding")
        bound.add(handoff_id)
    if bound != set(handoffs):
        raise ValueError("missing receipt")
    return {"valid": True, "handoffs": sorted(handoffs)}


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(
            args.manifest.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_invalid_constant,
        )
        result = validate(manifest)
    except (OSError, UnicodeError, ValueError, RecursionError):
        print("invalid manifest", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
