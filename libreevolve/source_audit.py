"""Offline comparison of declared source pins with a local inventory."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_object)


def audit(manifest, inventory, base, expected_count=None):
    """Return deterministic report; invalid inputs or observations fail closed."""
    if expected_count is not None and (type(expected_count) is not int or expected_count <= 0):
        raise ValueError("expected count must be a positive integer")
    errors, records = [], []
    if not isinstance(manifest, list) or not isinstance(inventory, list):
        raise ValueError("manifest and inventory must be arrays")
    pins, observed = {}, {}
    for label, rows, target, keys in (
        ("manifest", manifest, pins, {"id", "edition", "size", "sha256"}),
        ("inventory", inventory, observed, {"id", "edition", "path"}),
    ):
        for row in rows:
            if not isinstance(row, dict) or set(row) != keys:
                raise ValueError(f"invalid {label} record fields")
            ident, edition = row["id"], row["edition"]
            if not isinstance(ident, str) or not ident.strip() or ident != ident.strip() or not isinstance(edition, str) or not edition.strip() or edition != edition.strip():
                raise ValueError(f"invalid {label} id or edition")
            if ident in target:
                raise ValueError(f"duplicate {label} id: {ident}")
            if label == "manifest" and (type(row["size"]) is not int or row["size"] < 0 or not isinstance(row["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
                raise ValueError(f"invalid pin: {ident}")
            if label == "inventory" and (not isinstance(row["path"], str) or not row["path"]):
                raise ValueError(f"invalid path: {ident}")
            target[ident] = row
    if expected_count is not None and len(pins) != expected_count:
        errors.append(f"expected count: {expected_count}, declared count: {len(pins)}")
    if not pins:
        errors.append("manifest is empty")
    for ident in sorted(pins.keys() | observed.keys()):
        pin, item = pins.get(ident), observed.get(ident)
        if pin is None:
            errors.append(f"unexpected id: {ident}")
            continue
        records.append({k: pin[k] for k in ("id", "edition", "size", "sha256")})
        if item is None:
            errors.append(f"missing id: {ident}")
            continue
        if pin["edition"] != item["edition"]:
            errors.append(f"edition mismatch: {ident}")
        try:
            data = (base / item["path"]).read_bytes()
        except (OSError, ValueError):
            errors.append(f"unreadable bytes: {ident}")
            continue
        if len(data) != pin["size"]:
            errors.append(f"size mismatch: {ident}")
        if hashlib.sha256(data).hexdigest() != pin["sha256"]:
            errors.append(f"sha256 mismatch: {ident}")
    return {"ok": not errors, "count": len(pins), "sources": records, "errors": errors}


def _positive_count(value):
    try:
        count = int(value)
        if count > 0:
            return count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected count must be a positive integer")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="JSON array of declared pins")
    parser.add_argument("inventory", help="JSON array of local observations")
    parser.add_argument("--expected-count", type=_positive_count, help="require this many unique declared IDs")
    args = parser.parse_args(argv)
    try:
        report = audit(_load(args.manifest), _load(args.inventory), Path(args.inventory).resolve().parent, args.expected_count)
    except (OSError, ValueError, UnicodeError) as exc:
        report = {"ok": False, "count": 0, "sources": [], "errors": [str(exc)]}
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
