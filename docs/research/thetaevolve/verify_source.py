#!/usr/bin/env python3
"""Verify the locally supplied arXiv v1 PDF before auditing its contents."""

import argparse
import hashlib
import pathlib
import re
import sys

EXPECTED_SIZE = 3949612
MANIFEST = pathlib.Path(__file__).with_name("SHA256SUMS")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=pathlib.Path, help="local 2511.23473v1 PDF")
    args = parser.parse_args()
    try:
        manifest = MANIFEST.read_text(encoding="ascii")
        match = re.fullmatch(r"([0-9a-f]{64})  2511[.]23473v1[.]pdf\n", manifest)
        if match is None:
            raise ValueError("invalid checksum manifest")
        expected_sha256 = match.group(1)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"Cannot read checksum manifest: {error}", file=sys.stderr)
        return 2
    digest = hashlib.sha256()
    size = 0
    try:
        with args.pdf.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
    except OSError as error:
        print(f"Cannot read source: {error}", file=sys.stderr)
        return 2
    if size != EXPECTED_SIZE or digest.hexdigest() != expected_sha256:
        print(f"Source mismatch: size={size} sha256={digest.hexdigest()}", file=sys.stderr)
        return 1
    print("Verified arXiv 2511.23473v1 source bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
