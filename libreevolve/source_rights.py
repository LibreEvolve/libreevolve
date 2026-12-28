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


def check_manifest(raw, manifest_raw):
    """Compare validated declarations with an independent list of source editions."""
    result = receipt(raw)
    manifest = json.loads(manifest_raw, object_pairs_hook=_object)
    if not isinstance(manifest, list) or not manifest:
        raise ValueError("manifest must be a nonempty array")
    sources = {}
    for row in manifest:
        if not isinstance(row, dict) or set(row) != {"id", "edition"}:
            raise ValueError("invalid manifest fields")
        if not _text(row["id"]) or not _text(row["edition"]):
            raise ValueError("manifest fields must be nonempty trimmed text")
        if row["id"] in sources:
            raise ValueError("duplicate manifest source id")
        sources[row["id"]] = row["edition"]

    records = {row["id"]: row for row in result["records"]}
    findings = []
    for source in sorted(sources.keys() | records.keys()):
        if source not in records:
            findings.append({"source": source, "action": "coverage", "reason": "missing source"})
            continue
        if source not in sources:
            findings.append({"source": source, "action": "coverage", "reason": "unexpected source"})
        elif records[source]["edition"] != sources[source]:
            findings.append({"source": source, "action": "edition", "reason": "edition mismatch"})
        for action in ACTIONS:
            status = records[source]["declarations"][action]
            if status != "stated":
                findings.append({"source": source, "action": action, "reason": status})
    return {"receipt": result, "findings": findings}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", help="UTF-8 JSON source-rights records")
    parser.add_argument("--manifest", help="independent JSON array of source IDs and editions to check")
    args = parser.parse_args(argv)
    try:
        raw = Path(args.records).read_bytes()
        result = (check_manifest(raw, Path(args.manifest).read_bytes())
                  if args.manifest is not None else receipt(raw))
    except (OSError, ValueError, UnicodeError, TypeError) as exc:
        print(f"invalid rights records: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 1 if args.manifest is not None and result["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
