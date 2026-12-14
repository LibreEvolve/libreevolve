"""Compare a candidate identity with a pinned, locally retained Crossref record."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote

from libreevolve.source_audit import _object


def check(candidate, receipt, raw):
    fields = {"title", "authors", "doi", "edition"}
    if not isinstance(candidate, dict) or set(candidate) != fields:
        raise ValueError("candidate must contain title, authors, doi, edition")
    if not all(isinstance(candidate[k], str) and candidate[k].strip() == candidate[k] and candidate[k] for k in ("title", "doi", "edition")):
        raise ValueError("invalid candidate field")
    if not isinstance(candidate["authors"], list) or not candidate["authors"] or any(not isinstance(a, str) or not a or a.strip() != a for a in candidate["authors"]):
        raise ValueError("invalid authors")
    if not re.fullmatch(r"10\.\d{4,9}/\S+", candidate["doi"], re.I):
        raise ValueError("invalid DOI")
    if not isinstance(receipt, dict) or set(receipt) != {"url", "sha256"}:
        raise ValueError("invalid receipt")
    # Require the API endpoint for this exact DOI, not an arbitrary claimed source.
    expected_url = "https://api.crossref.org/works/" + quote(candidate["doi"], safe="/")
    if receipt["url"] != expected_url:
        raise ValueError("receipt URL does not match DOI endpoint")
    if not isinstance(receipt["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"]) or hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError("record hash mismatch")
    data = json.loads(raw, object_pairs_hook=_object)
    message = data["message"]
    titles = message["title"]
    authors = message["author"]
    if not isinstance(titles, list) or len(titles) != 1 or not isinstance(titles[0], str):
        raise ValueError("ambiguous title")
    if not isinstance(authors, list) or not authors:
        raise ValueError("missing authors")
    names = []
    for author in authors:
        if not isinstance(author, dict) or not isinstance(author.get("given"), str) or not isinstance(author.get("family"), str) or not author["given"] or not author["family"]:
            raise ValueError("ambiguous author")
        names.append(author["given"] + " " + author["family"])
    observed = {"title": titles[0], "authors": names, "doi": message["DOI"], "edition": message["edition-number"]}
    errors = [f"{field} mismatch" for field in ("title", "authors", "doi", "edition") if candidate[field] != observed[field]]
    return {"ok": not errors, "record_sha256": receipt["sha256"], "errors": errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate")
    parser.add_argument("receipt")
    parser.add_argument("record")
    args = parser.parse_args(argv)
    try:
        candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"), object_pairs_hook=_object)
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8"), object_pairs_hook=_object)
        report = check(candidate, receipt, Path(args.record).read_bytes())
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
        report = {"ok": False, "errors": [str(exc)]}
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
