"""Audit coverage of an independently supplied set of source IDs offline."""
import argparse
import json
from pathlib import Path
import sys

from libreevolve.metadata_identity import check
from libreevolve.source_audit import _load, audit


def coverage(expected, records, base):
    if not isinstance(expected, list) or not expected or any(not isinstance(x, str) or not x or x.strip() != x for x in expected) or len(set(expected)) != len(expected):
        raise ValueError("expected IDs must be a nonempty unique string array")
    if not isinstance(records, list):
        raise ValueError("records must be an array")
    found, results = {}, []
    for row in records:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"].strip() != row["id"]:
            raise ValueError("invalid record ID")
        ident = row["id"]
        if ident in found:
            raise ValueError(f"duplicate record ID: {ident}")
        found[ident] = row
    errors = [f"missing id: {x}" for x in sorted(set(expected) - found.keys())]
    errors += [f"unexpected id: {x}" for x in sorted(found.keys() - set(expected))]
    for ident in sorted(found):
        row = found[ident]
        try:
            if row.get("kind") == "bytes" and set(row) == {"id", "kind", "pin", "observation"}:
                if not isinstance(row["pin"], dict) or not isinstance(row["observation"], dict) or row["pin"].get("id") != ident or row["observation"].get("id") != ident:
                    raise ValueError("record ID mismatch")
                result = audit([row["pin"]], [row["observation"]], base)
            elif row.get("kind") == "crossref" and set(row) == {"id", "kind", "candidate", "receipt", "path"} and isinstance(row["path"], str) and row["path"]:
                result = check(row["candidate"], row["receipt"], (base / row["path"]).read_bytes())
            else:
                raise ValueError("invalid record fields or kind")
            if not result["ok"]:
                errors.append(f"failed audit: {ident}")
            results.append({"id": ident, "kind": row["kind"], "result": result})
        except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
            errors.append(f"invalid audit: {ident}: {exc}")
    return {"ok": not errors, "expected_count": len(expected), "records": results, "errors": errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected")
    parser.add_argument("records")
    args = parser.parse_args(argv)
    try:
        report = coverage(_load(args.expected), _load(args.records), Path(args.records).resolve().parent)
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        report = {"ok": False, "expected_count": 0, "records": [], "errors": [str(exc)]}
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
