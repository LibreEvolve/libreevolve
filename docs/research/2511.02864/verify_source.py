#!/usr/bin/env python3
"""Verify the independently acquired versioned public PDF."""
import argparse
import hashlib
from pathlib import Path
import re
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    args = parser.parse_args()
    try:
        manifest = Path(__file__).with_name("SHA256SUMS").read_text(encoding="ascii")
        match = re.fullmatch(r"([0-9a-f]{64})  2511[.]02864v3[.]pdf\n", manifest)
        if match is None:
            raise ValueError("invalid checksum manifest")
        digest = hashlib.sha256()
        size = 0
        with args.pdf.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"Cannot verify source: {error}", file=sys.stderr)
        return 2
    if size != 12141713 or digest.hexdigest() != match.group(1):
        print("Source mismatch", file=sys.stderr)
        return 1
    print("Verified arXiv 2511.02864v3 source bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
