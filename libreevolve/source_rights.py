"""Validate declared source-rights records and emit a deterministic receipt.

This records assertions; it does not determine legal permission or verify issuers.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ACTIONS = ("quote", "artifact", "derivative")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def receipt(raw):
    data = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(data, list) or not data:
        raise ValueError("records must be a nonempty array")
    records, seen = [], set()
    for row in data:
        if not isinstance(row, dict) or set(row) != {"id", "edition", "authority", "scope", "license", "statement", "rights"}:
            raise ValueError("invalid record fields")
        if any(not _text(row[k]) for k in ("id", "edition", "authority", "scope", "license", "statement")):
            raise ValueError("record fields must be nonempty trimmed text")
        if row["id"] in seen:
            raise ValueError("duplicate source id")
        seen.add(row["id"])
        rights = row["rights"]
        if not isinstance(rights, dict) or set(rights) != set(ACTIONS) or any(v not in ("stated", "denied", "unknown") for v in rights.values()):
            raise ValueError("invalid rights declarations")
        records.append({**{k: row[k] for k in ("id", "edition", "authority", "scope", "license", "statement")},
                        "declarations": rights,
                        "unresolved_or_denied": any(rights[k] != "stated" for k in ACTIONS)})
    return {"input_sha256": hashlib.sha256(raw).hexdigest(), "records": sorted(records, key=lambda x: x["id"])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", help="UTF-8 JSON source-rights records")
    args = parser.parse_args(argv)
    try:
        result = receipt(Path(args.records).read_bytes())
    except (OSError, ValueError, UnicodeError, TypeError) as exc:
        print(f"invalid rights records: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
