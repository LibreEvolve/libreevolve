"""Validate a fictional offline profile; this module never launches work."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def validate(data: bytes, expected_sha256: str) -> str:
    """Check exact input identity and a deliberately small, inert JSON contract."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected SHA-256 must be 64 lowercase hexadecimal characters")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256:
        raise ValueError("input SHA-256 mismatch")
    try:
        profile = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid UTF-8 JSON") from exc
    if not isinstance(profile, dict) or set(profile) != {"format", "host", "security"}:
        raise ValueError("expected exactly format, host and security")
    if profile["format"] != "fictional-profile-v1":
        raise ValueError("unsupported format")
    if profile["host"] != "fictional-local":
        raise ValueError("unsupported host; distributed profiles are unavailable")
    if profile["security"] != "no-execution":
        raise ValueError("unsupported security setting")
    return digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--sha256", required=True, help="trusted SHA-256 of exact input bytes")
    args = parser.parse_args(argv)
    try:
        digest = validate(args.profile.read_bytes(), args.sha256)
    except (OSError, ValueError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 1
    print(f"accepted fictional profile sha256:{digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
