"""Offline byte audit and separate bibliography comparison.

``bibliography(expected, records, base, expected_count=None)`` accepts a
nonempty mapping of expected IDs to pins and exactly one record per ID.
Each pin contains ``title``, ordered ``authors``, ``doi``, ``edition`` and, when
available, ``license_evidence``. Every citation field must match the verified
candidate exactly. The mapping must
come from the intended bibliography, independently of the records being checked.
Each record has exactly ``id``, ``identity`` and ``license``. Each of the
latter is either ``{"status": "unresolved", "reason": nonempty_string}``,
or a verified assertion. A verified identity has ``status``, ``candidate``,
``receipt`` and ``path``: candidate and receipt follow metadata_identity.check;
path points to the retained raw Crossref response relative to base. A verified
license contains only ``status`` and ``declared``. The declaration must exactly
match ``license_evidence`` in the pin for that ID. Both must be nonempty strings
without surrounding whitespace. If evidence is absent, only an explicitly
unresolved license is accepted.

The returned report separates errors, unresolved reasons and fully verified
count. Unresolved assertions are accepted but never counted as verified;
contradictions and absent evidence fail. Ordering is deterministic. Neither
local evidence nor a matching digest authenticates its origin, establishes
rights, or proves that the expected list represents a real bibliography.
The byte audit CLI and its pin format are independent of this API.
"""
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



def bibliography(expected, records, base, expected_count=None):
    """Compare independently supplied citation records and local evidence."""
    # Imported here because metadata_identity uses this module's JSON loader.
    from libreevolve.metadata_identity import check

    if expected_count is not None and (type(expected_count) is not int or expected_count <= 0):
        raise ValueError("expected count must be a positive integer")
    def valid_string(value):
        return isinstance(value, str) and bool(value) and value.strip() == value

    if (not isinstance(expected, dict) or not expected
            or any(not valid_string(ident) or not isinstance(pin, dict)
                   or set(pin) not in (
                       {"title", "authors", "doi", "edition"},
                       {"title", "authors", "doi", "edition", "license_evidence"},
                   )
                   or ("license_evidence" in pin and not valid_string(pin["license_evidence"]))
                   or not valid_string(pin["title"])
                   or not isinstance(pin["authors"], list) or not pin["authors"]
                   or any(not valid_string(author) for author in pin["authors"])
                   or not valid_string(pin["doi"])
                   or not re.fullmatch(r"10\.\d{4,9}/\S+", pin["doi"], re.I)
                   or not valid_string(pin["edition"])
                   for ident, pin in expected.items())):
        raise ValueError("expected pins must map IDs to title, ordered authors, DOI, edition and optional license evidence")
    if not isinstance(records, list):
        raise ValueError("records must be an array")
    found = {}
    for row in records:
        if not isinstance(row, dict) or not valid_string(row.get("id")):
            raise ValueError("invalid record ID")
        ident = row["id"]
        if ident in found:
            raise ValueError(f"duplicate record ID: {ident}")
        found[ident] = row

    errors, unresolved = [], []
    if expected_count is not None and len(expected) != expected_count:
        errors.append(f"expected count: {expected_count}, declared count: {len(expected)}")
    errors.extend(f"missing id: {ident}" for ident in sorted(set(expected) - found.keys()))
    errors.extend(f"unexpected id: {ident}" for ident in sorted(found.keys() - set(expected)))
    verified_count = 0
    for ident in sorted(set(expected) & found.keys()):
        row = found[ident]
        if set(row) != {"id", "identity", "license"}:
            errors.append(f"invalid record fields: {ident}")
            continue
        valid = True
        complete = True
        for field in ("identity", "license"):
            part = row[field]
            try:
                if not isinstance(part, dict):
                    raise ValueError("invalid fields")
                if part.get("status") == "unresolved":
                    if set(part) != {"status", "reason"} or not valid_string(part["reason"]):
                        raise ValueError("invalid unresolved fields")
                    unresolved.append(f"{ident}: {field}: {part['reason']}")
                    complete = False
                elif part.get("status") == "verified" and field == "identity":
                    if set(part) != {"status", "candidate", "receipt", "path"} or not valid_string(part["path"]):
                        raise ValueError("invalid verified identity fields")
                    result = check(part["candidate"], part["receipt"], (Path(base) / part["path"]).read_bytes())
                    if not result["ok"]:
                        raise ValueError(", ".join(result["errors"]))
                    if any(part["candidate"][key] != expected[ident][key]
                           for key in ("title", "authors", "doi", "edition")):
                        raise ValueError("expected identity mismatch")
                elif part.get("status") == "verified" and field == "license":
                    if set(part) != {"status", "declared"} or not valid_string(part["declared"]):
                        raise ValueError("invalid verified license fields")
                    if "license_evidence" not in expected[ident]:
                        raise ValueError("missing license evidence")
                    if part["declared"] != expected[ident]["license_evidence"]:
                        raise ValueError("license mismatch")
                else:
                    raise ValueError("missing or invalid status")
            except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
                # Avoid platform-dependent exception text and local path disclosure.
                reason = "unreadable evidence" if isinstance(exc, OSError) else str(exc)
                errors.append(f"{ident}: {field}: {reason}")
                valid = False
        if valid and complete:
            verified_count += 1
    return {"ok": not errors, "expected_count": len(expected),
            "verified_count": verified_count, "unresolved": unresolved, "errors": errors}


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
