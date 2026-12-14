#!/usr/bin/env python3
"""Verify the locally supplied arXiv v1 PDF before auditing its contents."""

import argparse
import hashlib
import pathlib
import sys

EXPECTED_SIZE = 3949612
EXPECTED_SHA256 = "8e74933b2a4dddbf80a063fb88438c95b62b982a5167bbb77213ce1e3839715d"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=pathlib.Path, help="local 2511.23473v1 PDF")
    args = parser.parse_args()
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
    if size != EXPECTED_SIZE or digest.hexdigest() != EXPECTED_SHA256:
        print(f"Source mismatch: size={size} sha256={digest.hexdigest()}", file=sys.stderr)
        return 1
    print("Verified arXiv 2511.23473v1 source bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
